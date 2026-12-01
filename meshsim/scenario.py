# -*- coding: utf-8 -*-
"""测试数据生成: 几栋楼, 每层几十间房, 走廊长短不一,
有的房间带电设备多有的少, 带换电池和拔插座事件。"""
import random
from .core import Dev, Floor


def gen_floor(rng, fid, sim_days=7.0, door_rate_per_day=3.0):
    L = rng.choice([40, 48, 56, 64, 72]) + rng.uniform(-2, 2)
    room_w = 4.0
    n = max(9, int(L / room_w))          # 每侧房间数
    L = float(n) * room_w
    room_d = 6.0
    floor = Floor(fid, L, room_w, room_d)
    gw = Dev('%s-GW' % fid, 'gateway', 1.0, 0.0)   # 网关在走廊一端弱电井
    floor.devices[gw.did] = gw

    locks, plugs = [], []
    for i in range(n):
        for side in (1, -1):
            rid = '%s-%02d%s' % (fid, i, 'N' if side > 0 else 'S')
            x0 = i * room_w
            y0 = floor.cw2 if side > 0 else -(floor.cw2 + room_d)
            floor.rooms.append((x0, y0, x0 + room_w, y0 + room_d, rid))
            door_x = x0 + room_w * rng.uniform(0.3, 0.7)
            lock = Dev('%s-LOCK' % rid, 'lock', door_x, side * (floor.cw2 + 0.6), rid)
            th = Dev('%s-TH' % rid, 'sensor',
                     x0 + rng.uniform(0.5, 3.5), side * (floor.cw2 + rng.uniform(2.0, 5.0)), rid)
            mtr = Dev('%s-MTR' % rid, 'sensor',
                      min(door_x + 0.5, x0 + room_w - 0.3), side * (floor.cw2 + 0.4), rid)
            for d in (lock, th, mtr):
                floor.devices[d.did] = d
            locks.append(lock)
            # 有的房间带电设备多, 有的一半以上一个没有
            k = rng.choices([0, 1, 2, 3], weights=[5, 3, 1.5, 0.5])[0]
            for j in range(k):
                plug = Dev('%s-P%d' % (rid, j), 'router',
                           x0 + rng.uniform(0.4, 3.6),
                           side * (floor.cw2 + rng.uniform(0.5, 5.5)), rid)
                floor.devices[plug.did] = plug
                plugs.append(plug)

    # 走廊市电插座(规划器候选点位), 每 6m 一个, 左右交错
    xs = []
    x = 3.0
    k = 0
    while x < L - 1.0:
        xs.append((x, (floor.cw2 - 0.2) * (1 if k % 2 == 0 else -1)))
        x += 6.0
        k += 1
    floor.sockets = xs

    # ---- 事件 ----
    T = sim_days * 86400.0
    door, swap, unplug = {}, {}, {}
    for lk in locks:
        # 开门指令: 泊松过程, 平均 door_rate_per_day 次/天
        ts, t = [], 0.0
        while True:
            t += rng.expovariate(door_rate_per_day / 86400.0)
            if t >= T:
                break
            ts.append(round(t, 1))
        door[lk.did] = ts
        # 换电池: 平均 30 天一次(新楼保洁勤)
        ts, t = [], 0.0
        while True:
            t += rng.expovariate(1.0 / (30 * 86400.0))
            if t >= T:
                break
            ts.append(round(t, 1))
        if ts:
            swap[lk.did] = ts
    for pg in plugs:
        # 拔插座: 约 35% 的插座在仿真期内被拔过一次, 1~48h 后插回(或没插回)
        if rng.random() < 0.35:
            t0 = rng.uniform(3600, T - 7200)
            dur = rng.uniform(3600, 48 * 3600)
            t1 = t0 + dur if t0 + dur < T else None
            unplug.setdefault(pg.did, []).append((round(t0, 1),
                                                  round(t1, 1) if t1 else None))
    return floor, {'door': door, 'swap': swap, 'unplug': unplug}


def gen_building(seed, bid, n_floors=4, sim_days=7.0):
    rng = random.Random(seed)
    floors, events = [], []
    for f in range(n_floors):
        fl, ev = gen_floor(rng, '%sF%d' % (bid, f + 1), sim_days=sim_days)
        floors.append(fl)
        events.append(ev)
    return floors, events


def naive_join_times(floor, seed):
    """随手装: 设备随机先后上电, 一小时内装完。"""
    rng = random.Random(seed)
    return {d.did: rng.uniform(0, 3600)
            for d in floor.devices.values() if d.kind != 'gateway'}
