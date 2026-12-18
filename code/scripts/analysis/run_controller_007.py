"""Run only the approved controller ablations. No production-arm edits."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback

import numpy as np

from edi_metrics import DT, zone_mask
from run_behavior_006 import BASE, check_baseline, file_write, hashfile

OUT = Path('code/outputs/replay/0.0.7')
RUNS = OUT/'runs'
ARMS = ('A0', 'Brake', 'Lane', 'Both')
SEEDS = tuple(range(240, 260))
ANCHOR = 400
OFFSETS = dict(A0=(False, False), Brake=(True, False), Lane=(False, True), Both=(True, True))


def read(p):
    return json.loads(p.read_text(encoding='utf-8'))


def cached(seed, arm='A0'):
    return BASE/('pilot' if seed == 240 else 'batch')/f'{arm}_{seed}.npz'


def hashes():
    code = Path(__file__).resolve().parents[1]
    files = [Path(__file__), code/'analysis/edi_metrics.py']
    files += [code/'hdm'/f'{name}.py' for name in (
        'aad_fast', 'hdm_core_v3', 'hdm_core_v2', 'hdm_fast', 'hdm_msg', 'mobil',
        'run_s1_batch', 'run_076_periodic', 'run_070a_v7_smoke', 'controller_v7', 'communication')
              if (code/'hdm'/f'{name}.py').is_file()]
    return {p.name: hashfile(p) for p in files}


def npz(path, **arrays):
    tmp = path.with_name(path.stem + '.partial.npz')
    np.savez_compressed(tmp, **arrays)
    tmp.replace(path)


def output_paths(tag):
    return [RUNS/f'{tag}{end}' for end in ('.npz', '_detail.npz', '_events.json', '_actions.json')]


def receipt(arm, seed, verify=False):
    tag = f'{arm}_{seed}'
    p = RUNS/f'{tag}_run.json'
    if not p.exists():
        return None
    r = read(p)
    if r.get('error') or not r.get('saved') or r.get('hashes') != hashes():
        return None
    if not all(x.is_file() for x in output_paths(tag)):
        return None
    if verify:
        assert r['saved'] == {x.name: hashfile(x) for x in output_paths(tag)}, tag
    return r


def run(job):
    arm, seed = job
    if old := receipt(arm, seed, verify=True):
        return old
    try:
        return simulate(arm, seed)
    except Exception:
        tag = f'{arm}_{seed}'
        failure = dict(arm=arm, seed=seed, error=traceback.format_exc(), hashes=hashes())
        rev = failure['hashes'][Path(__file__).name][:12]
        file_write(RUNS/f'{tag}_{rev}_failure.json', failure)
        print(failure['error'], flush=True)
        return failure


def simulate(arm, seed):
    import controller_v7 as ctrl
    import hdm_core_v3 as h
    import hdm_fast as fast
    import run_076_periodic as bind
    import run_s1_batch as runner

    assert not {k: v for k, v in os.environ.items() if k.startswith('AAD_') and v and k != 'AAD_FAST'}
    assert h._FAST and bind.TPRIME == 1.0 and bind.R_MSG == 1500.0 and ctrl._DECEL_CAP == 3.0
    brake, lane = OFFSETS[arm]
    hw, side, warm, obs, hold, road = 45., 80., 20., 300., 120., 15000.
    mp = runner._patch_controller()
    assert (mp.a_th, mp.min_gap_safe, mp.b_safe, mp.ttc_min_lc, mp.T_lc) == (.2, 30., .01, 4., 3.)
    cfg = dict(hw=hw, hw_side=side, warm=warm, obs=obs, hold=hold, lc_ttc_min=8.,
               lc_gap_min=25., L=road, n_lanes=3, n_veh=709, Tprime=1., n_a=1,
               source_target=bind.V_TARGET_EVENT, message_radius=bind.R_MSG, penetration=1.,
               decel_cap=ctrl._DECEL_CAP, tau_comm=0., tau_react=1., dt=bind.DT,
               mobil=asdict(mp), auto_lc=False, lc_skip_mobil=False, noise=True)
    original, original_risk = h.run, h.compute_frame_risk_multilane
    eaten, pending, risk_gaps = [], set(), []
    def watch_risk(*a, **kw):
        vals = original_risk(*a, **kw)
        risk_gaps.append(vals[2] <= 0.)
        return vals

    def watch_run(*a, **kw):
        assert not a and kw['N'] == cfg['n_veh'] and kw['periodic'] and kw['seed'] == seed
        assert kw['Tprime'] == cfg['Tprime'] and kw['n_a'] == cfg['n_a']
        actual_hook, orders = kw['acc_hook'], kw['lc_trigger']
        def watch_hook(**args):
            for vid in sorted(pending - set(orders)):
                eaten.append(dict(frame=int(args['k']), vid=int(vid)))
            a = actual_hook(**args)
            pending.clear()
            pending.update(orders)
            return a
        return original(**(kw | dict(acc_hook=watch_hook)))

    h.run, h.compute_frame_risk_multilane = watch_run, watch_risk
    fast.innov_start('record')  # Observe the existing random stream without replaying rounded draws.
    try:
        out, z = bind.run_one('10' if arm == 'A0' else '11b', seed, obs=obs, warm=warm, L=road,
                              hw=hw, hw_side=side, hold=hold, n_lanes=3, mobil_params=mp,
                              controller=True, msg_mode='gradient' if brake else 'lanechange',
                              lane_change=True, lc_gap_min=25., lc_ttc_min=8., lc_skip_mobil=False,
                              penetration=1., noise=True,
                              hook_kw=dict(v2_control=arm!='A0', no_lc_permit=not lane,
                                           v2_no_brake=True, tau_react=1., tau_comm=0.))
    finally:
        h.run, h.compute_frame_risk_multilane = original, original_risk
        draws = fast.innov_stop(n_step=6400, n_veh=709)

    hook = z['_hook']
    x, v, lanes = (z[k] for k in ('hist_x', 'hist_v', 'hist_lane'))
    assert len(risk_gaps) == 6400 and x.shape == (6401,709)
    assert hook.v2_no_brake and hook.no_lc_permit == (not lane) and hook.ctl.config.tau_act == 0
    assert hook.ctl.config.T_act == DT and hook.t_adv == 20. and hook.w_tail == -3.18
    assert hook.tau_comm == 0 and hook.loss == 0 and hook.t_adv_vec is None
    receipts = {int(r.vehicle_id): dict(vid=int(r.vehicle_id), t=r.t_adopt, rejection=r.reject_code,
                                       target=r.v_tgt, initial=r.v_base) for r in hook.ctl.records}
    assert set(receipts) == set(hook.per_vehicle_rx) and len(receipts) == len(hook.ctl.records)
    assert not any(r['rejection'] is not None for r in receipts.values()), receipts
    generic = np.asarray(hook.a_hdm_hist)
    message = np.asarray(hook.a_msg_hist)
    actual = z['hist_a'][1:]
    # The fixed source bypasses the controller; its zero in a_msg_hist is a placeholder.
    request = np.isfinite(message)
    request[:,0] = False
    dominates = request & (message < generic - 1e-12)
    slower = actual < generic - 1e-12
    slower[:,0] = False
    assert np.array_equal(dominates, slower), arm
    assert np.allclose(actual[:,1:], np.minimum(generic[:,1:], message[:,1:]), atol=1e-12, rtol=0.), arm
    assert np.allclose(v[1:,1:], np.maximum(v[:-1,1:] + actual[:,1:]*DT, 0), atol=1e-12, rtol=0.), arm
    assert bool(slower.any()) == brake and bool(request.any()) == brake
    f, i = np.nonzero(request)
    assert set(map(int, i)) <= set(receipts)
    events, orders = z['lc_events'], z['v2_log']
    assert all(e['kind']=='lc' and e['vid'] in receipts for e in orders)
    assert bool(orders) == lane and bool(eaten) == lane
    lookup = {(round(e['t_start']/DT), e['veh_id']): e for e in events}
    assert len({(e['frame'],e['vid']) for e in eaten}) == len(eaten)
    executed = [lookup[e['frame'],e['vid']] for e in eaten]
    ord_clock = {e['vid']: e['t'] for e in orders}
    assert len(ord_clock) == len(orders)
    assert all(e['t_start'] >= ord_clock[e['veh_id']] + hook.tau_react - 1e-9 for e in executed)
    assert not hook.infeasible_steps
    zone = zone_mask(x, x[ANCHOR,0], road)
    zone[:ANCHOR+1] = False
    zone[:,0] = False
    gap_bad = np.concatenate((np.zeros((1,709), bool), np.asarray(risk_gaps)))
    lead = z['hist_leader'][zone]
    iz = np.nonzero(zone)[1]
    assert np.all(lead >= 0)
    vf = v[zone]
    xzone = x[zone]
    frames = np.nonzero(zone)[0]
    dv = vf-v[frames,lead]
    g = (x[frames,lead]-xzone) % road-h.P.L
    tq = np.divide(g,dv,out=np.full_like(g,np.inf),where=(g>0)&(dv>0))
    tt, d = z['ttc'][zone], z['drac'][zone]
    assert np.all(tt <= tq+1e-9)
    assert np.allclose(d, np.divide(dv**2,2*g,out=np.zeros_like(g),where=(g>0)&(dv>0)), atol=1e-8, rtol=1e-10)
    fw = x.astype(np.float32)
    fw_zone = zone_mask(fw, float(fw[ANCHOR,0]), road)
    fw_zone[:ANCHOR+1] = False
    fw_zone[:,0] = False
    tag = f'{arm}_{seed}'
    a, b, c, p = output_paths(tag)
    npz(a, x=fw, v=v.astype(np.float32), lane=lanes.astype(np.int8), drac=z['drac'].astype(np.float32))
    npz(b, frames=frames.astype(np.int16), cars=iz.astype(np.int16), ttc=tt, ttc_same=tq,
        drac=d, risk_leader=lead.astype(np.int16), bad=gap_bad[zone], frame_bad=np.argwhere(gap_bad),
        request_frame=(f+1).astype(np.int16), request_vid=i.astype(np.int16),
        a_msg=message[f,i], a_hdm=generic[f,i], a_exec=actual[f,i])
    file_write(c, events)
    file_write(p, dict(received=sorted(receipts.values(), key=lambda r:r['vid']), requests=orders,
                       completed_or_started=executed,
                       observation=dict(msg_command_frames=int(request.sum()),
                                        applied_frames=int(slower.sum()), applied_vehicles=int(slower.any(axis=0).sum()),
                                        impulse_mps=float((generic[slower]-actual[slower]).sum()*DT),
                                        message_gain_cap=float(ctrl._DECEL_CAP))))
    row = dict(arm=arm, seed=seed, run_arm=out['arm'], mode=hook.msg_mode, cfg=cfg,
               switches=dict(gradient=brake, message_lane_change=lane, message_fallback=False),
               n_rx=len(receipts), n_orders=len(orders), n_msg_lc=len(executed), n_lc_events=len(events),
               lane_changes=int((np.diff(lanes,axis=0)!=0).sum()), lc_pending=sorted(pending),
               contact=out['contact_frames'], contact_legacy=out['contact_frames_legacy_1d'],
               edi_far=out['edi_far'], edi_near=out['edi_near'], min_gap=out['min_gap'],
               zone_precision_diffs=int((zone!=fw_zone).sum()), native_draws=int(np.isfinite(draws).sum()),
               native_draws_hash=hashlib.sha256(draws.tobytes()).hexdigest(),
               code=subprocess.check_output(['git','rev-parse','--short','HEAD'],text=True).strip(),
               hashes=hashes(), saved={k.name:hashfile(k) for k in (a,b,c,p)}, secs=out['elapsed_s'])
    file_write(RUNS/f'{tag}_run.json', row)
    print(arm, seed, row['edi_far'], row['contact'], row['n_msg_lc'], row['secs'], flush=True)
    return row


def gate(name):
    p = OUT/f'{name}_pass.json'
    r = read(p)
    assert r['passed'] and r['run_hashes'] == hashes(), p
    from evaluate_controller_007 import audit_hashes
    assert r['audit_hashes'] == audit_hashes(), p


def main():
    p = argparse.ArgumentParser()
    p.add_argument('phase', choices=['pilot', 'contact', 'batch'])
    p.add_argument('--workers', type=int, default=6)
    a = p.parse_args()
    RUNS.mkdir(parents=True, exist_ok=True)
    if a.phase == 'pilot':
        check_baseline()  # Read accepted A0/V2A1; never rerun the original V2A1.
        jobs = [(arm,240) for arm in ARMS]
    elif a.phase == 'contact':
        gate('pilot')
        jobs = [('Lane',244)]
    else:
        gate('pilot')
        gate('contact')
        jobs = [(arm,s) for s in SEEDS for arm in ARMS[1:] if receipt(arm,s,verify=True) is None]
    print(a.phase, 'jobs', len(jobs), flush=True)
    if jobs:
        with ProcessPoolExecutor(max_workers=min(a.workers,len(jobs)),max_tasks_per_child=1) as pool:
            rows = list(pool.map(run, jobs))
        if any(r.get('error') for r in rows):
            raise SystemExit(1)


if __name__ == '__main__':
    main()
