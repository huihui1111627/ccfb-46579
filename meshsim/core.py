# -*- coding: utf-8 -*-
"""低功耗无线 mesh 组网仿真核心。

按真实协议(类 Zigbee / 802.15.4 树状网)的行为建模:
  - 网关 = coordinator, 每层一个 to 一个; 带电插座 = router(可中转);
    门锁 / 温湿度 / 水电表 = sleepy end device(电池, 周期性醒来 poll 父节点)
  - 入网: 设备上电后扫描信号够格的父节点, 按 RSSI 从好到差尝试,
    父节点子设备表有空位才收; 满了就换下一个, 都没有 = 入网失败, 退避重试
  - 子设备表: 每个父节点容量有限; 休眠子设备超过 child_timeout 没有 poll,
    表项被老化清除(换电池后"原来的位置"就是被这个机制+别人占位弄丢的)
  - 间接消息暂存: 给休眠设备的下行消息(开门指令)存在父节点的间接队列里,
    队列槽位有限, 暂存超过 buffer_timeout 就过期丢弃
  - 路由修复: 父节点失联(拔电)后, 子设备 poll 无应答 -> 孤儿 -> 先尝试
    orphan rejoin 找回老父节点, 找不到就重新走完整入网流程
"""
import heapq
import math
import random
import zlib

# ---------------- 射频参数 ----------------
TX_DBM = 0.0          # 发射功率
PL0_DB = 40.0         # 1m 参考路径损耗
PL_EXP = 3.0          # 室内路径损耗指数
SENS_DBM = -97.0      # 接收灵敏度
WALL_DB = 12.0        # 每堵隔墙衰减
JOIN_MARGIN_DB = 3.0  # 入网留的余量
NOISE_STD_DB = 2.0    # 每对链路的固定测量扰动

GW_CAP = 16           # 网关直连子设备上限
GW_PROC_S = 0.02      # 网关处理时延
HOP_S = 0.015         # 每一跳转发时延
DEAD_ROUTER_S = 120.0 # 中转多久挂不回网, 子设备判定它死了各自逃生

# ---------------- 门锁能耗模型 ----------------
POLL_MAS = 0.5        # 每次醒来 poll 的电量 (mA·s)
OPEN_MAS = 220.0      # 开一次锁(电机)
REJOIN_MAS = 8.0      # 一次重新入网扫描
SLEEP_MA = 0.008      # 休眠电流 8uA
LOCK_CAP_MAH = 4800.0   # 8节AA
SENSOR_CAP_MAH = 240.0  # 纽扣电池
SENSOR_REPORT_MAS = 0.4
SENSOR_REPORT_S = 300.0


class Dev(object):
    __slots__ = ('did', 'kind', 'x', 'y', 'room', 'parent', 'children', 'joined',
                 'online', 'polling', 'last_poll', 'next_poll', 'buffers',
                 'first_join_t', 'unjoined_since', 'offline_s', 'joined_s',
                 'join_mark', 'rejoins', 'opens', 'join_attempts')

    def __init__(self, did, kind, x, y, room=None):
        self.did = did
        self.kind = kind          # gateway / router / lock / sensor
        self.x = x
        self.y = y
        self.room = room
        self.reset()

    def reset(self):
        self.parent = None
        self.children = []
        self.joined = False
        self.online = True        # False = 被拔掉(断电)
        self.polling = False      # 电池设备是否在周期 poll
        self.last_poll = 0.0
        self.next_poll = 0.0
        self.buffers = {}         # 父节点用: child_did -> [msg_id,...] 间接队列
        self.first_join_t = None
        self.unjoined_since = None
        self.offline_s = 0.0      # 首次入网之后又掉线的累计时长
        self.joined_s = 0.0       # 累计在网时长
        self.join_mark = None
        self.rejoins = 0
        self.opens = 0
        self.join_attempts = 0

    @property
    def sleepy(self):
        return self.kind in ('lock', 'sensor')


class Floor(object):
    """楼层几何: 中间走廊 + 两侧等宽房间, 用于解析式算隔墙数。"""

    def __init__(self, fid, length, room_w, room_d, corridor_w=2.4):
        self.fid = fid
        self.L = length
        self.room_w = room_w
        self.room_d = room_d
        self.cw2 = corridor_w / 2.0
        self.rooms = []           # (x0, y0, x1, y1, room_id)
        self.devices = {}
        self.sockets = []         # 走廊市电插座候选点 (x, y)
        self._rssi_cache = {}

    def walls_between(self, ax, ay, bx, by):
        w = 0
        # 走廊与房间之间的水平墙 y=+-cw2
        for yw in (self.cw2, -self.cw2):
            if (ay - yw) * (by - yw) < 0:
                xc = ax + (bx - ax) * (yw - ay) / (by - ay)
                if 0.0 <= xc <= self.L:
                    w += 1
        # 房间之间的竖直隔墙 x=k*room_w (只在房间区 |y|>cw2 存在)
        if ax != bx:
            lo, hi = min(ax, bx), max(ax, bx)
            k0 = int(math.floor(lo / self.room_w)) + 1
            k1 = int(math.floor(hi / self.room_w))
            for k in range(k0, k1 + 1):
                xw = k * self.room_w
                if lo < xw < hi:
                    yc = ay + (by - ay) * (xw - ax) / (bx - ax)
                    if abs(yc) > self.cw2:
                        w += 1
        return w

    def rssi(self, a, b):
        """链路 RSSI, 每对设备一个固定值(带一次性的测量扰动), 全楼缓存。"""
        key = (a.did, b.did) if a.did < b.did else (b.did, a.did)
        v = self._rssi_cache.get(key)
        if v is None:
            d = math.hypot(a.x - b.x, a.y - b.y)
            w = self.walls_between(a.x, a.y, b.x, b.y)
            base = TX_DBM - PL0_DB - 10 * PL_EXP * math.log10(max(d, 0.5)) - WALL_DB * w
            rng = random.Random(zlib.crc32(('%s|%s' % key).encode()))
            v = base + rng.gauss(0, NOISE_STD_DB)
            self._rssi_cache[key] = v
        return v


class Params(object):
    def __init__(self, wake_interval=1.0, buffer_timeout=8.0, buffer_slots=1,
                 child_cap=8, child_timeout=300.0, join_retry_s=60.0,
                 sim_days=7.0):
        self.wake_interval = wake_interval   # 门锁醒来 poll 的间隔 (s)
        self.buffer_timeout = buffer_timeout # 父节点替睡着的子设备暂存消息的时长 (s)
        self.buffer_slots = buffer_slots     # 每个子设备的间接消息槽数
        self.child_cap = child_cap           # 每个中转的子设备表上限
        self.child_timeout = child_timeout   # 子设备表项老化时间 (s)
        self.join_retry_s = join_retry_s     # 入网失败退避重试间隔 (s)
        self.sim_days = sim_days

    def as_dict(self):
        return dict(wake_interval=self.wake_interval,
                    buffer_timeout=self.buffer_timeout,
                    buffer_slots=self.buffer_slots,
                    child_cap=self.child_cap,
                    child_timeout=self.child_timeout,
                    join_retry_s=self.join_retry_s,
                    sim_days=self.sim_days)


class Sim(object):
    """离散事件仿真器。事件: 入网尝试/开门指令/投递/过期/换电池/拔插/老化。"""

    def __init__(self, floor, devices, params, events, join_times, seed=0,
                 planned=None):
        self.floor = floor
        self.p = params
        self.planned = planned or {}   # 规划指定的父节点 did -> did (施工/commissioning)
        self.devices = {d.did: d for d in devices}
        self.gateway = [d for d in devices if d.kind == 'gateway'][0]
        self.routers = [d for d in devices if d.kind == 'router']
        self.ends = [d for d in devices if d.sleepy]
        self.events = events
        self.join_times = join_times
        self.rng = random.Random(seed)
        self.t = 0.0
        self.seq = 0
        self.heap = []
        self.pending = {}          # msg_id -> msg
        self.mid = 0
        self.latencies = []
        self.drops = {}
        self.cmd_total = 0
        self.aged_out = 0
        self.door_paths = []       # 可视化采样
        self.stale_parents = set() # 可能有陈旧子表项的父节点
        self.T = params.sim_days * 86400.0

    # ---------- 基础 ----------
    def schedule(self, t, kind, arg):
        self.seq += 1
        heapq.heappush(self.heap, (t, self.seq, kind, arg))

    def cap_of(self, p):
        return GW_CAP if p.kind == 'gateway' else self.p.child_cap

    def _attach(self, d, p, t):
        d.parent = p
        if d not in p.children:
            p.children.append(d)
        first = d.first_join_t is None
        d.joined = True
        d.polling = True
        d.last_poll = t
        if d.sleepy:
            d.next_poll = t + self.rng.uniform(0, self.p.wake_interval)
        d.join_mark = t
        if first:
            d.first_join_t = t
        else:
            d.rejoins += 1
            if d.unjoined_since is not None:
                d.offline_s += t - d.unjoined_since
                d.unjoined_since = None

    def _mark_offline(self, d, t):
        if d.join_mark is not None:
            d.joined_s += t - d.join_mark
            d.join_mark = None
        if d.first_join_t is not None and d.unjoined_since is None:
            d.unjoined_since = t

    def _descendants(self, d):
        seen = set()
        stack = list(d.children)
        while stack:
            c = stack.pop()
            if c.did in seen:
                continue
            seen.add(c.did)
            stack.extend(c.children)
        return seen

    def try_join(self, d, t):
        """完整入网流程: 孤儿恢复优先, 否则按 RSSI 找有空位的父节点。"""
        if d.parent is not None and d not in d.parent.children:
            d.parent = None
        # 不能挂到自己的子孙下面, 否则树成环(真实协议用树深度/地址分配避免)
        desc = self._descendants(d) if d.kind == 'router' else ()
        cands = []
        for p in [self.gateway] + self.routers:
            if p is d or p.did in desc or not p.online or not p.joined:
                continue
            r = self.floor.rssi(d, p)
            if r >= SENS_DBM + JOIN_MARGIN_DB:
                cands.append((r, p))
        cands.sort(key=lambda rp: -rp[0])
        # 1) 老父节点还留着我的表项 -> 孤儿重入网, 不占新槽位
        old = d.parent
        if old is not None and old.online and old.joined and d in old.children:
            for r, p in cands:
                if p is old:
                    self._attach(d, old, t)
                    return True
        # 2) 规划施工时指定的父节点优先(commissioning)
        pp = self.planned.get(d.did)
        if pp is not None:
            p = self.devices.get(pp)
            if (p is not None and p.online and p.joined
                    and p.did not in desc
                    and len(p.children) < self.cap_of(p)
                    and self.floor.rssi(d, p) >= SENS_DBM + JOIN_MARGIN_DB):
                if d.parent is not None and d in d.parent.children:
                    self.stale_parents.add(d.parent.did)
                self._attach(d, p, t)
                return True
        # 3) 全新入网: 需要空槽位
        for r, p in cands:
            if len(p.children) < self.cap_of(p):
                if d.parent is not None and d in d.parent.children:
                    # 老父节点的表项不主动清, 等老化 -> 槽位被占着
                    self.stale_parents.add(d.parent.did)
                self._attach(d, p, t)
                return True
        return False

    # ---------- 事件处理 ----------
    def h_join(self, did, t):
        d = self.devices.get(did)
        if d is None or d.joined or not d.online:
            return
        d.join_attempts += 1
        if not self.try_join(d, t):
            self.schedule(t + self.p.join_retry_s * self.rng.uniform(0.8, 1.2), 'join', did)

    def h_orphan(self, did, t):
        """休眠设备 poll 无应答, 发现自己是孤儿, 立刻重入网。"""
        d = self.devices.get(did)
        if d is None or d.joined:
            return
        d.polling = True
        d.join_attempts += 1
        if not self.try_join(d, t):
            self.schedule(t + self.p.join_retry_s * self.rng.uniform(0.8, 1.2), 'join', did)

    def h_door(self, did, t):
        lock = self.devices.get(did)
        if lock is None:
            return
        self.cmd_total += 1
        if not lock.joined or lock.parent is None:
            self.drop(lock, t, 'lock_offline', None)
            return
        chain = []
        p = lock.parent
        ok = True
        seen = set()
        while p is not None and p.kind != 'gateway':
            if p.did in seen or not p.online or not p.joined:
                ok = False
                break
            seen.add(p.did)
            chain.append(p)
            p = p.parent
        if not ok or p is None:
            self.drop(lock, t, 'uplink_broken', None)
            return
        parent = lock.parent
        arrival = t + GW_PROC_S + (len(chain) + 1) * HOP_S
        buf = parent.buffers.setdefault(lock.did, [])
        if len(buf) >= self.p.buffer_slots:
            self.drop(lock, t, 'buffer_full', None)
            return
        self.mid += 1
        mid = self.mid
        expiry = arrival + self.p.buffer_timeout
        msg = {'id': mid, 'lock': lock.did, 'parent': parent.did, 't0': t,
               'arrival': arrival,
               'path': [self.gateway.did] + [c.did for c in reversed(chain)] + [lock.did]}
        self.pending[mid] = msg
        buf.append(mid)
        # 门锁下一次醒来 poll 的时刻
        wi = self.p.wake_interval
        np_ = lock.next_poll
        if np_ < arrival:
            np_ += math.ceil((arrival - np_) / wi) * wi
        lock.next_poll = np_
        if np_ > expiry:
            self.schedule(expiry, 'expire', mid)   # 等不到下次醒来就过期了
        else:
            self.schedule(np_, 'deliver', mid)

    def _buf_remove(self, parent, cid, mid):
        buf = parent.buffers.get(cid)
        if buf and mid in buf:
            buf.remove(mid)

    def h_deliver(self, mid, t):
        msg = self.pending.pop(mid, None)
        if msg is None:
            return
        lock = self.devices[msg['lock']]
        parent = self.devices[msg['parent']]
        if not lock.joined or lock.parent is not parent or not parent.online:
            self._buf_remove(parent, lock.did, mid)
            self.drop(lock, msg['t0'], 'parent_lost', msg)
            return
        self._buf_remove(parent, lock.did, mid)
        lat = t - msg['t0']
        self.latencies.append(lat)
        lock.opens += 1
        self.sample_path(msg, True, lat, None)

    def h_expire(self, mid, t):
        msg = self.pending.pop(mid, None)
        if msg is None:
            return
        parent = self.devices[msg['parent']]
        self._buf_remove(parent, msg['lock'], mid)
        self.drop(self.devices[msg['lock']], msg['t0'], 'expired', msg)

    def h_swap(self, did, t):
        """换电池: 设备断电重启丢网络状态; 父节点表项留着, 开始老化。"""
        lock = self.devices.get(did)
        if lock is None:
            return
        if lock.joined:
            lock.joined = False
            lock.polling = False
            self._mark_offline(lock, t)
            lock.last_poll = t
            if lock.parent is not None:
                self.stale_parents.add(lock.parent.did)
        # 保洁换电池要 1~10 分钟
        self.schedule(t + self.rng.uniform(60, 600), 'join', did)

    def _orphan_children(self, r, t):
        """父节点没了, 子设备成孤儿: 带电的很快发现, 休眠的等下次 poll。"""
        for ch in list(r.children):
            r.children.remove(ch)
            ch.parent = None
            if ch.kind == 'router':
                if ch.joined:
                    ch.joined = False
                    if ch.join_mark is not None:
                        ch.joined_s += t - ch.join_mark
                        ch.join_mark = None
                self.schedule(t + self.rng.uniform(2, 8), 'join', ch.did)
                # 若它自己也挂不回网, 它的子设备随后也要逃生
                self.schedule(t + DEAD_ROUTER_S, 'deadcheck', ch.did)
            else:
                if ch.joined:
                    ch.joined = False
                    ch.polling = False
                    self._mark_offline(ch, t)
                wi = self.p.wake_interval
                np_ = ch.next_poll
                if np_ < t:
                    np_ += math.ceil((t - np_) / wi) * wi
                ch.next_poll = np_
                self.schedule(np_, 'orphan', ch.did)

    def h_deadcheck(self, did, t):
        """中转长时间没挂回网, 它的子设备判定它死了, 各自重新找上级。"""
        r = self.devices.get(did)
        if r is None or r.joined or not r.online:
            return
        self._orphan_children(r, t)

    def h_unplug(self, did, t):
        """中转被拔掉: 暂存消息全丢, 子设备表清空, 所有子设备成孤儿。"""
        r = self.devices.get(did)
        if r is None or not r.online:
            return
        r.online = False
        if r.joined:
            r.joined = False
            if r.join_mark is not None:
                r.joined_s += t - r.join_mark
                r.join_mark = None
        for cid, mids in list(r.buffers.items()):
            for mid in mids:
                msg = self.pending.pop(mid, None)
                if msg:
                    self.drop(self.devices[msg['lock']], msg['t0'], 'parent_offline', msg)
        r.buffers.clear()
        self._orphan_children(r, t)

    def h_replug(self, did, t):
        r = self.devices.get(did)
        if r is None or r.online:
            return
        r.online = True
        self.schedule(t + self.rng.uniform(5, 15), 'join', did)  # 重新上电启动

    def h_aging(self, _arg, t):
        """子设备表老化: 超过 child_timeout 没 poll 的休眠子设备, 表项清除。"""
        for pid in list(self.stale_parents):
            p = self.devices.get(pid)
            if p is None:
                self.stale_parents.discard(pid)
                continue
            still = False
            for ch in list(p.children):
                if ch.kind == 'router':
                    continue
                if ch.joined and ch.parent is p and ch.polling:
                    continue
                if t - ch.last_poll > self.p.child_timeout:
                    p.children.remove(ch)
                    if ch.parent is p:
                        ch.parent = None
                    self.aged_out += 1
                else:
                    still = True
            if not still:
                self.stale_parents.discard(pid)
        self.schedule(t + 60.0, 'aging', None)

    # ---------- 记录 ----------
    def drop(self, lock, t, cause, msg):
        self.drops[cause] = self.drops.get(cause, 0) + 1
        self.sample_path(msg, False, None, cause, lock=lock)

    def sample_path(self, msg, ok, lat, cause, lock=None):
        if len(self.door_paths) >= 60:
            return
        if msg is None:
            if ok or len(self.door_paths) >= 30:
                return
            path = [lock.did]
            t0 = None
        else:
            path = msg['path']
            t0 = msg['t0']
        self.door_paths.append({'lock': (lock.did if lock is not None else msg['lock']),
                                'path': path, 'ok': ok,
                                'lat': (round(lat, 3) if lat is not None else None),
                                'cause': cause})

    # ---------- 主循环 ----------
    def run(self):
        for d in self.devices.values():
            d.reset()
        self.gateway.joined = True   # 网关是网络起点, 永远在网
        self.gateway.join_mark = 0.0
        for did, t in self.join_times.items():
            if did in self.devices:
                self.schedule(t, 'join', did)
        for did, times in self.events.get('door', {}).items():
            for t in times:
                self.schedule(t, 'door', did)
        for did, times in self.events.get('swap', {}).items():
            for t in times:
                self.schedule(t, 'swap', did)
        for did, eps in self.events.get('unplug', {}).items():
            for (t0, t1) in eps:
                self.schedule(t0, 'unplug', did)
                if t1 is not None:
                    self.schedule(t1, 'replug', did)
        self.schedule(60.0, 'aging', None)
        handlers = {'join': self.h_join, 'orphan': self.h_orphan, 'door': self.h_door,
                    'deliver': self.h_deliver, 'expire': self.h_expire,
                    'swap': self.h_swap, 'unplug': self.h_unplug,
                    'replug': self.h_replug, 'aging': self.h_aging,
                    'deadcheck': self.h_deadcheck}
        while self.heap:
            t, _, kind, arg = heapq.heappop(self.heap)
            if t > self.T:
                break
            self.t = t
            handlers[kind](arg, t)
        self.finalize()
        return self.results()

    def finalize(self):
        T = self.T
        for d in self.devices.values():
            if d.join_mark is not None:
                d.joined_s += T - d.join_mark
                d.join_mark = None
            if d.unjoined_since is not None:
                d.offline_s += T - d.unjoined_since
                d.unjoined_since = None

    def lock_battery_months(self, d):
        polls = d.joined_s / self.p.wake_interval
        mas = polls * POLL_MAS + d.opens * OPEN_MAS + d.rejoins * REJOIN_MAS + SLEEP_MA * self.T
        avg_ma = mas / self.T
        return LOCK_CAP_MAH / avg_ma / 720.0

    def sensor_battery_months(self, d):
        polls = d.joined_s / max(self.p.wake_interval, SENSOR_REPORT_S)
        mas = polls * SENSOR_REPORT_MAS + SLEEP_MA * self.T
        avg_ma = mas / self.T
        return SENSOR_CAP_MAH / avg_ma / 720.0

    def results(self):
        locks = [d for d in self.ends if d.kind == 'lock']
        sensors = [d for d in self.ends if d.kind == 'sensor']
        lats = sorted(self.latencies)
        n = len(lats)

        def pct(q):
            return round(lats[min(n - 1, int(q * n))], 3) if n else None

        batt = sorted(self.lock_battery_months(d) for d in locks)
        never = [d.did for d in self.ends if d.first_join_t is None]
        initial_fail = sum(1 for d in self.ends
                           if d.first_join_t is None
                           or d.first_join_t - self.join_times.get(d.did, 0) > 3600)
        offline_end = [d.did for d in self.ends if not d.joined]
        sensor_lost = sum((self.T - d.joined_s) / SENSOR_REPORT_S for d in sensors)
        sensor_total = sum(self.T / SENSOR_REPORT_S for d in sensors)
        return {
            'n_devices': len(self.devices),
            'n_ends': len(self.ends),
            'n_routers': len(self.routers),
            'cmd_total': self.cmd_total,
            'cmd_delivered': n,
            'cmd_dropped': self.cmd_total - n,
            'drops': dict(self.drops),
            'lat_p50': pct(0.5), 'lat_p95': pct(0.95), 'lat_p99': pct(0.99),
            'lat_mean': round(sum(lats) / n, 3) if n else None,
            'latencies': [round(x, 3) for x in self.latencies],
            'never_joined': never,
            'initial_fail': initial_fail,
            'offline_lock_hours': round(sum(d.offline_s for d in locks) / 3600.0, 1),
            'offline_end': offline_end,
            'rejoins': sum(d.rejoins for d in self.devices.values()),
            'aged_out': self.aged_out,
            'batt_min': round(batt[0], 1) if batt else None,
            'batt_median': round(batt[len(batt) // 2], 1) if batt else None,
            'sensor_lost_pct': round(100.0 * sensor_lost / max(1.0, sensor_total), 2),
            'tree': {d.did: (d.parent.did if d.parent else None) for d in self.devices.values()},
            'joined_final': {d.did: d.joined for d in self.devices.values()},
            'door_paths': self.door_paths,
        }
