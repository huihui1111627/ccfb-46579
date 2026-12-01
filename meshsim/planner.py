# -*- coding: utf-8 -*-
"""规划器: 决定每层在哪些走廊插座补带电中转, 以及入网顺序。

目标:
  1. 每个门锁/传感器至少有 `redundancy` 个信号够格的候选父节点
     (换电池/拔插座丢了老位置还能挂上备胎)
  2. 所有中转自身能多级连回网关, 且每个中转也有备用父节点
  3. 容量留余量(headroom): 分配时只用每个父节点 80% 的槽位,
     剩下的留给换电池/拔插座后的重新入网 —— 否则故障一发生,
     子设备发现所有候选父节点都满了, 永远挂不回去
  4. 入网顺序: 中转按离网关跳数分层先入网, 终端最后 ——
     避免终端抢占槽位、中转无父可挂
输出新增中继点位、每个设备的指定父节点(施工 commissioning 用)和入网时刻。
"""
from .core import Dev, GW_CAP, SENS_DBM, JOIN_MARGIN_DB

TH = SENS_DBM + JOIN_MARGIN_DB

def plan_floor(floor, params, redundancy=2, max_extra=14, headroom=0.65):
    devices = list(floor.devices.values())
    gw = [d for d in devices if d.kind == 'gateway'][0]
    plugs = [d for d in devices if d.kind == 'router']
    ends = [d for d in devices if d.sleepy]
    relays = [Dev('%s-CR%d' % (floor.fid, k), 'router', x, y)
              for k, (x, y) in enumerate(floor.sockets)]

    def ok(a, b):
        return floor.rssi(a, b) >= TH

    added = []

    def pool():
        return [gw] + plugs + added

    def infra():
        # 骨干设施: 网关 + 走廊中继(不受租客拔插座影响)
        return [gw] + added

    # ---------- 1) 覆盖: 每个终端 >= redundancy 个可行父节点, 且至少 1 个是骨干 ----------
    for _ in range(max_extra * 3):
        pl = pool()
        inf = infra()
        lack = [d for d in ends
                if sum(1 for p in pl if ok(d, p)) < redundancy
                or not any(ok(d, p) for p in inf)]
        if not lack or len(added) >= max_extra:
            break
        best, bestscore = None, 0
        for c in relays:
            if c in added or not any(ok(c, p) for p in pl):
                continue
            gain = sum(1 for d in lack if ok(d, c))
            if gain > bestscore:
                best, bestscore = c, gain
        if best is None:
            # 没有能直接覆盖的中继候选 -> 先加桥接点把网延伸过去
            cands = [c for c in relays if c not in added and any(ok(c, p) for p in pl)]
            if not cands:
                break
            tgt = lack[0]
            best = min(cands, key=lambda c: (c.x - tgt.x) ** 2 + (c.y - tgt.y) ** 2)
        added.append(best)

    # ---------- 2) 主干: 先沿走廊把中继连成骨干, 租客插座再往上挂 ----------
    used = {}

    def cap_of(p):
        return GW_CAP if p.kind == 'gateway' else params.child_cap

    def slots_left(p):
        # 规划只用 headroom 比例的槽位, 余量留给故障后的重新入网
        return max(1, int(cap_of(p) * headroom)) - used.get(p.did, 0)

    def use(p):
        used[p.did] = used.get(p.did, 0) + 1

    parent = {}          # 中转的指定父节点
    connected = [gw]
    order = []           # 中转入网顺序(父先于子)

    def connect_backbone(routers):
        remaining = list(routers)
        for _ in range(300):
            if not remaining:
                break
            progress = False
            for r in list(remaining):
                cands = [(floor.rssi(r, p), p) for p in connected
                         if ok(r, p) and slots_left(p) > 0]
                if cands:
                    cands.sort(key=lambda rp: -rp[0])
                    p = cands[0][1]
                    parent[r.did] = p.did
                    use(p)
                    connected.append(r)
                    remaining.remove(r)
                    order.append(r)
                    progress = True
            if progress:
                continue
            if len(added) >= max_extra:
                break
            tgt = remaining[0]
            cands = [c for c in relays if c not in added and any(ok(c, p) for p in connected)]
            if not cands:
                break
            best = min(cands, key=lambda c: (c.x - tgt.x) ** 2 + (c.y - tgt.y) ** 2)
            added.append(best)
            remaining.append(best)
        return remaining

    connect_backbone(list(added))          # 骨干优先
    connect_backbone(list(plugs))          # 租客插座

    # ---------- 2b) 中转冗余: 每个中转至少 2 个可行父节点 ----------
    for _ in range(max_extra):
        pl = pool()
        need = [r for r in plugs + added
                if sum(1 for p in pl if p is not r and ok(r, p)) < 2]
        if not need or len(added) >= max_extra:
            break
        tgt = need[0]
        cands = [c for c in relays if c not in added and any(ok(c, p) for p in pl)]
        if not cands:
            break
        best = min(cands, key=lambda c: (c.x - tgt.x) ** 2 + (c.y - tgt.y) ** 2)
        added.append(best)
        pc = [(floor.rssi(best, p), p) for p in connected if ok(best, p) and slots_left(p) > 0]
        if pc:
            pc.sort(key=lambda rp: -rp[0])
            parent[best.did] = pc[0][1].did
            use(pc[0][1])
            connected.append(best)
            order.append(best)

    # ---------- 3) 终端主用父节点分配(信号最好且有规划槽位) ----------
    primary = {}
    unassigned = []

    def try_assign(d, pl):
        cands = [(floor.rssi(d, p), p) for p in pl if ok(d, p) and slots_left(p) > 0]
        if cands:
            cands.sort(key=lambda rp: -rp[0])
            p = cands[0][1]
            primary[d.did] = p.did
            use(p)
            return True
        return False

    pl = [gw] + [r for r in connected if r.kind == 'router']
    for d in sorted(ends, key=lambda d: sum(1 for p in pl if ok(d, p))):
        if not try_assign(d, pl):
            unassigned.append(d)
    for _ in range(max_extra):
        if not unassigned or len(added) >= max_extra:
            break
        tgt = unassigned[0]
        cands = [c for c in relays if c not in added and any(ok(c, p) for p in pl)]
        if not cands:
            break
        best = min(cands, key=lambda c: (c.x - tgt.x) ** 2 + (c.y - tgt.y) ** 2)
        added.append(best)
        pc = [(floor.rssi(best, p), p) for p in pl if ok(best, p) and slots_left(p) > 0]
        if pc:
            pc.sort(key=lambda rp: -rp[0])
            parent[best.did] = pc[0][1].did
            use(pc[0][1])
            if best not in connected:
                connected.append(best)
                order.append(best)
        pl.append(best)
        for d in list(unassigned):
            if try_assign(d, pl):
                unassigned.remove(d)

    # ---------- 4) 终端冗余兜底: 备胎父节点 + 至少 1 个骨干可达 ----------
    for d in ends:
        if len(added) >= max_extra:
            break
        backs = [p for p in pl if ok(d, p) and p.did != primary.get(d.did)]
        has_infra = any(ok(d, p) for p in infra())
        if not backs or not has_infra:
            cands = [c for c in relays if c not in added and any(ok(c, p) for p in pl)]
            if not cands:
                break
            best = min(cands, key=lambda c: (c.x - d.x) ** 2 + (c.y - d.y) ** 2)
            added.append(best)
            pc = [(floor.rssi(best, p), p) for p in pl if ok(best, p) and slots_left(p) > 0]
            if pc:
                pc.sort(key=lambda rp: -rp[0])
                parent[best.did] = pc[0][1].did
                use(pc[0][1])
                if best not in connected:
                    connected.append(best)
                    order.append(best)
            pl.append(best)

    # ---------- 5) 入网顺序: 中转按主干连接顺序(父先子后), 终端最后 ----------
    jt = {}
    all_routers = plugs + added
    for i, r in enumerate(order):
        jt[r.did] = 5.0 + i * 0.5
    t_end_routers = 5.0 + len(order) * 0.5
    for r in all_routers:
        if r.did not in jt:      # 没能规划入网的中转也照常上电(会重试)
            jt[r.did] = t_end_routers
    base = t_end_routers + 10.0
    assigned = [d for d in ends if d.did in primary]
    for i, d in enumerate(assigned):
        jt[d.did] = base + i * 0.5
    for d in ends:
        if d.did not in jt:
            jt[d.did] = base

    planned_parent = dict(parent)
    planned_parent.update(primary)
    info = {'primary': primary,
            'router_parent': parent,
            'planned_parent': planned_parent,
            'unassigned': [d.did for d in unassigned],
            'relays_added': [(r.did, round(r.x, 1), round(r.y, 1)) for r in added]}
    return added, jt, info
