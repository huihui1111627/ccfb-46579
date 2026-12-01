# -*- coding: utf-8 -*-
"""主入口: 生成测试楼栋 -> 随手装 vs 规划后对比 -> 参数扫描 -> HTML 报告。

用法: python3 run.py [--out report.html]
"""
import json
import sys
import time
from datetime import datetime

from meshsim.core import Params, Sim
from meshsim.scenario import gen_building, naive_join_times
from meshsim.planner import plan_floor
from meshsim.report import build_html

BASE = dict(wake_interval=1.0, buffer_timeout=8.0, buffer_slots=1,
            child_cap=8, child_timeout=300.0, join_retry_s=60.0, sim_days=7.0)
N_BUILDINGS = 3
FLOORS_PER_BUILDING = 4


def aggregate(results_list):
    agg = {'initial_fail': 0, 'never_joined': 0, 'cmd_total': 0, 'cmd_dropped': 0,
           'offline_lock_hours': 0.0, 'offline_end': 0, 'rejoins': 0, 'aged_out': 0,
           'drops': {}, 'latencies': [], 'batt_min': None, 'batt_median': None,
           'sensor_lost_pct': 0.0}
    batts = []
    sp = []
    for r in results_list:
        agg['initial_fail'] += r['initial_fail']
        agg['never_joined'] += len(r['never_joined'])
        agg['cmd_total'] += r['cmd_total']
        agg['cmd_dropped'] += r['cmd_dropped']
        agg['offline_lock_hours'] += r['offline_lock_hours']
        agg['offline_end'] += len(r['offline_end'])
        agg['rejoins'] += r['rejoins']
        agg['aged_out'] += r['aged_out']
        for k, v in r['drops'].items():
            agg['drops'][k] = agg['drops'].get(k, 0) + v
        agg['latencies'] += r['latencies']
        if r['batt_min'] is not None:
            batts.append(r['batt_min'])
        sp.append(r['sensor_lost_pct'])
    lats = sorted(agg['latencies'])
    n = len(lats)

    def pct(q):
        return round(lats[min(n - 1, int(q * n))], 3) if n else None
    agg['lat_p50'] = pct(0.5)
    agg['lat_p95'] = pct(0.95)
    agg['lat_p99'] = pct(0.99)
    agg['drop_pct'] = round(100.0 * agg['cmd_dropped'] / max(1, agg['cmd_total']), 2)
    agg['batt_min'] = min(batts) if batts else None
    agg['batt_median'] = round(sorted(batts)[len(batts) // 2], 1) if batts else None
    agg['sensor_lost_pct'] = round(sum(sp) / max(1, len(sp)), 2)
    agg['offline_lock_hours'] = round(agg['offline_lock_hours'], 1)
    return agg


def run_pair(floor, events, seed):
    """同一楼层跑 随手装 / 规划后 两个方案。"""
    params = Params(**BASE)
    jt_n = naive_join_times(floor, seed + 1)
    sim_n = Sim(floor, list(floor.devices.values()), params, events, jt_n, seed=seed + 2)
    res_n = sim_n.run()

    relays, jt_p, info = plan_floor(floor, params)
    devs_p = list(floor.devices.values()) + relays
    sim_p = Sim(floor, devs_p, params, events, jt_p, seed=seed + 3,
                planned=info['planned_parent'])
    res_p = sim_p.run()
    return res_n, res_p, info, relays, jt_p


def main():
    t0 = time.time()
    out = 'report.html'
    if '--out' in sys.argv:
        out = sys.argv[sys.argv.index('--out') + 1]

    floor_rows = []
    all_n, all_p = [], []
    viz = {}
    sweep_floors = []   # (floor, events, relays, jt_p) 供参数扫描复用

    for b in range(N_BUILDINGS):
        floors, events_list = gen_building(100 + b, 'B%d' % (b + 1),
                                           n_floors=FLOORS_PER_BUILDING,
                                           sim_days=BASE['sim_days'])
        for fi, (floor, ev) in enumerate(zip(floors, events_list)):
            res_n, res_p, info, relays, jt_p = run_pair(floor, ev, seed=1000 + b * 100 + fi)
            all_n.append(res_n)
            all_p.append(res_p)
            floor_rows.append({
                'fid': floor.fid, 'rooms': len(floor.rooms),
                'n_dev': res_n['n_devices'], 'relays': len(relays),
                'naive': {'initial_fail': res_n['initial_fail'],
                          'cmd_dropped': res_n['cmd_dropped'],
                          'lat_p95': res_n['lat_p95'],
                          'offline_lock_hours': res_n['offline_lock_hours'],
                          'batt_min': res_n['batt_min']},
                'planned': {'initial_fail': res_p['initial_fail'],
                            'cmd_dropped': res_p['cmd_dropped'],
                            'lat_p95': res_p['lat_p95'],
                            'offline_lock_hours': res_p['offline_lock_hours'],
                            'batt_min': res_p['batt_min']},
            })
            print('  %-6s 房间%d 设备%d 中继+%d | 入网失败 %d->%d | 开门丢失 %d->%d | p95 %s->%ss'
                  % (floor.fid, len(floor.rooms), res_n['n_devices'], len(relays),
                     res_n['initial_fail'], res_p['initial_fail'],
                     res_n['cmd_dropped'], res_p['cmd_dropped'],
                     res_n['lat_p95'], res_p['lat_p95']))
            if b == 0:  # 第一栋楼进可视化
                def scen(res, devs, relays_set):
                    return {
                        'devices': [[d.did, ('relay' if d.did in relays_set else d.kind),
                                     round(d.x, 2), round(d.y, 2),
                                     1 if res['joined_final'].get(d.did) else 0]
                                    for d in devs],
                        'edges': [[p, c] for c, p in res['tree'].items() if p],
                        'paths': res['door_paths'],
                    }
                devs_n = list(floor.devices.values())
                devs_p = devs_n + relays
                relay_ids = set(r.did for r in relays)
                viz[floor.fid] = {
                    'L': floor.L, 'cw2': floor.cw2, 'room_d': floor.room_d,
                    'rooms': [[r[0], r[1], r[2], r[3]] for r in floor.rooms],
                    'scenarios': {'naive': scen(res_n, devs_n, set()),
                                  'planned': scen(res_p, devs_p, relay_ids)},
                }
            if b == 0 and fi < 2:  # 前两层做参数扫描
                sweep_floors.append((floor, ev, relays, jt_p, info['planned_parent']))

    print('对比跑完 %.1fs, 开始参数扫描...' % (time.time() - t0))

    # ---- 参数扫描: 醒来间隔 × 暂存时间 × 子设备上限 ----
    sweep = []
    for floor, ev, relays, jt_p, planned_parent in sweep_floors:
        devs_p = list(floor.devices.values()) + relays
        for wake in (0.5, 1.0, 2.0, 4.0):
            for bt in (2.0, 4.0, 8.0, 16.0):
                for cap in (4, 8, 16):
                    p = Params(wake_interval=wake, buffer_timeout=bt, child_cap=cap,
                               sim_days=4.0)
                    s = Sim(floor, devs_p, p, ev, jt_p, seed=7, planned=planned_parent)
                    r = s.run()
                    n_end = max(1, r['n_ends'])
                    sweep.append({
                        'floor': floor.fid, 'wake': wake, 'bt': bt, 'cap': cap,
                        'join_rate': round(100.0 * (n_end - len(r['never_joined'])) / n_end, 1),
                        'drop_rate': round(100.0 * r['cmd_dropped'] / max(1, r['cmd_total']), 1),
                        'p95': r['lat_p95'],
                        'batt_min': r['batt_min'],
                        'offline_h': r['offline_lock_hours'],
                    })
    print('扫描完成 %.1fs' % (time.time() - t0))

    data = {
        'generated': datetime.now().strftime('%Y-%m-%d %H:%M'),
        'params': BASE,
        'summary': {'naive': aggregate(all_n), 'planned': aggregate(all_p)},
        'floors': floor_rows,
        'sweep': sweep,
        'viz': viz,
    }
    html = build_html(data)
    with open(out, 'w', encoding='utf-8') as f:
        f.write(html)
    slim = {k: v for k, v in data.items() if k != 'viz'}
    for s in slim['summary'].values():
        s['latencies'] = s['latencies'][:2000]
    with open('results.json', 'w', encoding='utf-8') as f:
        json.dump(slim, f, ensure_ascii=False, indent=1)

    S = data['summary']
    print('\n==== 总计 (%d 楼 x %d 层, %d 天) ====' % (N_BUILDINGS, FLOORS_PER_BUILDING, BASE['sim_days']))
    print('%-28s %12s %12s' % ('', '随手装', '规划后'))
    for label, k in [('入网失败设备', 'initial_fail'), ('开门指令丢失', 'cmd_dropped'),
                     ('丢失率%', 'drop_pct'), ('p95时延s', 'lat_p95'), ('p99时延s', 'lat_p99'),
                     ('门锁掉线设备·时', 'offline_lock_hours'), ('期末掉线设备', 'offline_end'),
                     ('最短电池寿命(月)', 'batt_min')]:
        print('%-28s %12s %12s' % (label, S['naive'][k], S['planned'][k]))
    print('\n报告: %s (%.1fs)' % (out, time.time() - t0))


if __name__ == '__main__':
    main()
