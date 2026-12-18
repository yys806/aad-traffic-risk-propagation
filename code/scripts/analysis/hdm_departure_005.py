"""Extract comparable cut-out events from archived HDM runs without simulation."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import json
import zipfile

import numpy as np
import pandas as pd

from departure_004 import BASE as REAL, FILES, digest
from risk_crosscheck_003 import ARMS, CAR, DT, END, K, L, LOG, OLD, check_log, event_frames, h, keyed_rows


OUT = Path('code/outputs/replay/0.0.5')
RATE = round(1 / DT)
WINDOWS = (2, 5, 8)


def load_run(arm, seed):
    folder = OLD / ('pilot' if seed == 240 else 'batch')
    row, path = keyed_rows([folder / 'batch.jsonl'])[arm, seed]
    ref = keyed_rows([LOG])[arm, seed][0]
    check_log(row, ref)
    tag = path.stem
    ep = folder / f'{tag}_events.json'
    vp = folder / f'{tag}_v2log.json'
    events = json.loads(ep.read_text(encoding='utf-8'))
    messages = json.loads(vp.read_text(encoding='utf-8'))
    with np.load(path, allow_pickle=False) as z:
        x, v, lane = (z[key] for key in ('x', 'v', 'lane'))
    assert len(events) == row['n_lc_events'] and row['contact'] == 0
    assert x.shape == v.shape == lane.shape == (END + 1, row['cfg']['n_veh'])
    assert np.isfinite(x).all() and np.isfinite(v).all() and (v >= 0).all()
    assert float(row['idm']['dt']) == DT and float(row['idm']['L']) == CAR
    assert not row.get('env', {}).get('AAD_IDM_TPRIME')
    return x.astype(float) % L, v.astype(float), lane, events, messages, path, ep, vp


def center_lanes(lane, events, fractional):
    center = lane.copy()
    y = (lane.astype(np.float32) + .5) * h.LANE_WIDTH
    for k, changes in enumerate(fractional):
        for car, to, lateral in changes:
            y[k, car] = lateral
    anchors = []
    duration = h.MobilParams().T_lc
    for event in events:
        start = round(event['t_start'] / DT)
        finish = start + round(duration / DT)
        cross = start + round(duration / (2 * DT))
        car, target = event['veh_id'], event['to_lane']
        center[cross:finish, car] = target
        anchors.append(cross)
    return center, y, anchors


def physical_neighbors(x, lane):
    order = np.argsort(lane.astype(float) * (2 * L) + x, axis=1, kind='stable')
    frames = np.arange(len(x))[:, None]
    order_lane = lane[frames, order]
    first = order_lane != np.roll(order_lane, 1, axis=1)
    last = order_lane != np.roll(order_lane, -1, axis=1)
    assert np.all(first.sum(axis=1) == 3) and np.all(last.sum(axis=1) == 3)
    next_car = np.roll(order, -1, axis=1)
    next_car[last] = order[first]
    forward, backward = np.empty(order.shape, np.int16), np.empty(order.shape, np.int16)
    forward[frames, order] = next_car
    backward[frames, next_car] = order
    assert (forward != np.arange(order.shape[1])).all()
    return forward, backward


def gap(x, frame, follower, leader):
    return (x[frame, leader] - x[frame, follower]) % L - CAR


def until_change(data, invalid=None):
    diff = np.r_[data[:-1] != data[1:], np.ones_like(data[:1], dtype=bool)]
    if invalid is not None:
        diff[:-1] |= invalid[1:]
    return np.minimum.accumulate(np.where(diff, np.arange(len(data), dtype=np.int16)[:, None], END)[::-1], axis=0)[::-1]


def density(x, y, at, cars):
    result = np.empty(len(at), np.int16)
    for lo in range(0, len(at), 2048):
        sl = slice(lo, lo + 2048)
        t, i = at[sl], cars[sl]
        dx = np.abs(x[t] - x[t, i][:, None])
        dx = np.minimum(dx, L - dx)
        dy = y[t] - y[t, i][:, None]
        result[sl] = ((dx**2 + dy**2) <= 50**2).sum(axis=1) - 1
    return result


def features(x, v, lane, y, forward, g, ends, frames, cars, treat):
    b = frames - 1
    o = forward[b, cars]
    n = forward[b, o]
    oldgap = g[b, cars]
    targetgap0 = gap(x, frames, cars, n)
    ready = np.ones(len(frames), dtype=bool)
    seen_end = np.minimum(ends[frames, cars], np.where(treat, END, ends[frames, o]))
    record = dict(frame=frames, veh=cars, old=o, new=n, treat=treat, has=ready,
                  lane=lane[b, cars], x=x[b, cars], y=y[b, cars], kind=np.ones(len(frames), np.int8),
                  okind=np.ones(len(frames), np.int8), density=density(x, y, b, cars), v=v[b, cars],
                  oldgap=oldgap, closing=v[b, cars]-v[b, o],
                  newclose=v[b, cars]-v[b, n], released=CAR+g[b, o], newgap=targetgap0,
                  acc0=(v[b, cars]-v[b-1, cars])/DT, old_acc=(v[b, o]-v[b-1, o])/DT,
                  a1=v[b, cars]-v[frames-RATE, cars], a2=v[frames-RATE, cars]-v[frames-2*RATE, cars],
                  a3=v[frames-2*RATE, cars]-v[frames-3*RATE, cars],
                  pre_gap_change=oldgap-g[frames-RATE, cars], stable_n=forward[frames-RATE, o]==n,
                  geo=gap(x, b, cars, n) - (oldgap+CAR+g[b, o]), anchor_v=v[frames, cars],
                  newspeed=v[b, n], d_src=(x[K, 0] - x[b, cars]) % L,
                  target_frames=seen_end-frames)
    lane_end = until_change(lane)[frames, cars]
    for window in WINDOWS:
        e = np.minimum(frames + RATE * window, END)
        full = frames + RATE * window <= END
        seen = full & (seen_end >= e)
        endgap = gap(x, e, cars, n)
        for col, values in dict(dv=np.where(full, v[e, cars]-v[frames, cars], np.nan),
                                stay=full & (lane_end >= e), full=full, intact=full & (ends[frames,cars] >= e),
                                self_lc=(lane_end < END) & (lane_end < frames+RATE*window), seen=seen,
                                shrink=np.where(seen, targetgap0-endgap, np.nan),
                                finalgap=np.where(seen, endgap, np.nan)).items():
            record[f'{col}{window}'] = values
    return pd.DataFrame(record)


def geometry_leader(x, lanes, k, car):
    dx = (x[k] - x[k, car]) % L
    dx[(lanes[k] != lanes[k, car]) | (np.arange(len(dx)) == car)] = np.inf
    return int(np.argmin(dx))


def verify_rows(rows, x, v, lanes):
    max_area_error = 0.
    for r in rows.itertuples(index=False):
        b, k, f, o, n = r.frame-1, r.frame, r.veh, r.old, r.new
        assert geometry_leader(x, lanes, b, f) == o
        assert geometry_leader(x, lanes, b, o) == n
        assert geometry_leader(x, lanes, k, f) == (n if r.treat else o)
        assert abs(r.geo) < 1e-8
        assert np.isclose(r.newgap, gap(x, k, f, n))
        if not r.treat:
            assert geometry_leader(x, lanes, k, o) == n
            assert np.isclose(r.newgap, gap(x, k, f, o) + CAR + gap(x, k, o, n))
        for window in WINDOWS:
            j = k + RATE * window
            if not getattr(r, f'seen{window}'):
                continue
            assert all(geometry_leader(x, lanes, t, f) == (n if r.treat else o) for t in range(k, j+1))
            if not r.treat:
                assert all(geometry_leader(x, lanes, t, o) == n for t in range(k, j+1))
            delta = v[k:j+1, f] - v[k:j+1, n]
            error = abs(np.trapezoid(delta, dx=DT) - getattr(r, f'shrink{window}'))
            assert error < .008, (k, f, error)
            max_area_error = max(max_area_error, error)
            assert np.isclose(v[j, f]-v[k, f], getattr(r, f'dv{window}'))
    return max_area_error


def take_controls(x, v, center, ahead, gap0, age, anchors, treated_cars, direct):
    # Same lane and near the actual anchor in space and time, with pre-state
    # speed support. This prefilter uses no post-anchor control outcomes.
    near = np.zeros(x.shape, dtype=bool)
    for k, car in zip(anchors, treated_cars):
        b = k - 1
        lo, hi = max(0, b-300*RATE), min(len(x)-1, b+300*RATE+1)
        dx = np.abs(x[lo:hi]-x[b, car])
        near[lo+1:hi+1] |= (np.minimum(dx, L-dx) <= 105) & (center[lo:hi]==center[b,car]) & (np.abs(v[lo:hi]-v[b,car])<=3.)
    k, c = np.where(near & ((np.arange(len(x))[:,None]+np.arange(x.shape[1]))%RATE==0))
    b = k - 1
    o = ahead[b, c]
    pre_n = ahead[b, o]
    good = ((age[b,c]>=3*RATE-1) & (ahead[k,c]==o) & (ahead[k,o]==pre_n) &
            (center[k,c]==center[b,c]) & (center[k,o]==center[b,o]) & (center[k,pre_n]==center[b,pre_n]) &
            (c!=0) & (o!=0) & (pre_n!=0) & (gap0[b,o]>0) & ~direct[c])
    return k[good], c[good]


def event_response(rows, x, v):
    for i, r in rows.iterrows():
        k, f, n = int(r.frame), int(r.veh), int(r.new)
        for window in WINDOWS:
            e = k + window*RATE
            if not r[f'stay{window}']:
                continue
            a = np.diff(v[k:e+1, f])/DT
            above = np.convolve(a>=.3, np.ones(round(.4/DT), dtype=int), mode='valid') == round(.4/DT)
            onset = np.flatnonzero(above)
            rows.loc[i, f'already{window}'] = bool(np.all(np.diff(v[k-round(.4/DT):k+1,f])/DT >= .3))
            rows.loc[i, f'onset{window}'] = onset[0]*DT if len(onset) else np.nan
            if r[f'seen{window}']:
                t = np.arange(k,e+1)
                d = np.maximum(v[t,f]-v[t,n], 0.)
                g = gap(x,t,f,n)
                assert (g>0).all()
                rows.loc[i, f'ttc{window}'] = int((2*d>g).any())
                rows.loc[i, f'drac{window}'] = int((d**2/(2*g)>3.4).any())


def extract(job):
    arm, seed = job
    x, v, lane, events, messages, path, ep, vp = load_run(arm, seed)
    fractional = event_frames(events, lane)
    center, y, anchors = center_lanes(lane, events, fractional)
    forward, backward = physical_neighbors(x, center)
    fidx = np.arange(len(x))[:, None]
    car_ids = np.arange(x.shape[1])
    g = gap(x, fidx, car_ids, forward)
    invalid_pair = (g <= 0) | (forward == 0)
    fixed = np.array(sorted({int(e['vid']) for e in messages}), dtype=int)
    direct = np.isin(car_ids, fixed)
    diff = np.r_[np.ones_like(center[:1], bool), (np.diff(center, axis=0)!=0)|(np.diff(forward, axis=0)!=0)]
    age = fidx - np.maximum.accumulate(np.where(diff | invalid_pair, fidx, 0), axis=0)
    pair_end = np.minimum(until_change(forward, invalid_pair), until_change(center))
    flags = []
    for k, ev in zip(anchors, events):
        o = ev['veh_id']; b = min(k-1, END)
        f, n = int(backward[b,o]), int(forward[b,o])
        reason = 'eligible'
        if k > END:
            reason = 'no_crossing'
        elif min(f,o,n) == 0 or f == n:
            reason = 'source_or_degenerate'
        elif age[b,f] < 3*RATE-1:
            reason = 'short_history'
        elif center[b,f]!=center[k,f] or center[b,n]!=center[k,n] or forward[k,f]!=n:
            reason = 'different_switch'
        elif min(g[b,f],g[b,o],g[k,f]) <= 0 or abs(gap(x,k,f,n)-gap(x,b,f,n))>=3.:
            reason = 'invalid_gap'
        mode = 'message' if 'msg_t_recv' in ev else 'natural'
        flags.append(dict(arm=arm, rec=seed, frame=k, old=o, veh=f, new=n, reason=reason, origin=mode,
                          direct=bool(direct[f]), old_start=ev['t_start'], old_end=ev['t_end']))
    flag = pd.DataFrame(flags)
    accepted = flag.query('reason == "eligible"').reset_index(drop=True)
    k, c = accepted.frame.to_numpy(int), accepted.veh.to_numpy(int)
    tr = features(x, v, center, y, forward, g, pair_end, k, c, np.ones(len(k),bool))
    tr = tr.merge(accepted.drop(columns=['reason','old','new']), on=['frame','veh'], validate='one_to_one')
    ck, cc = take_controls(x, v, center, forward, g, age, k, c, direct)
    ctrl = features(x, v, center, y, forward, g, pair_end, ck, cc, np.zeros(len(ck),bool))
    ctrl = ctrl.assign(origin='stable', direct=False, arm=arm, rec=seed)
    event_response(tr, x, v)
    checked = pd.concat([tr, ctrl.iloc[::max(1,len(ctrl)//30)].head(32)], ignore_index=True)
    max_error = verify_rows(checked, x, v, center)

    # Compare the same F against HDM's occupancy at the two observational anchors.
    for i,row in tr.iterrows():
        stop = min(round((row.old_start+h.MobilParams().T_lc)/DT),END)
        for key, fr in [('center', int(row.frame)), ('end', stop)]:
            occ = np.zeros(x.shape[1], bool)
            target = np.full(x.shape[1], -1)
            for car, to, _ in fractional[fr]:
                occ[car], target[car] = True, to
            extras = h._collect_intrusion_extras(y[fr].astype(float),occ,lane[fr],target,3,h.LANE_WIDTH,h.VEH_WIDTH)
            index = h.build_lane_index(x[fr],lane[fr], n_lanes=3, effective_extra=extras,period=L)
            tr.loc[i,'effective_'+key] = index.get_leader(int(row.veh))
            if key=='end':
                tr.loc[i,'end_dv2'] = v[fr+2*RATE,int(row.veh)]-v[fr,int(row.veh)] if fr+2*RATE<=END else np.nan
    run = OUT / 'runs'
    tag = f'{arm}_{seed}'
    tr.to_parquet(run/f'{tag}_events.parquet',index=False)
    ctrl.to_parquet(run/f'{tag}_controls.parquet',index=False)
    flag.to_csv(run/f'{tag}_flow.csv',index=False)
    receipt = dict(arm=arm, rec=seed, events=len(events), accepted=len(tr), controls=len(ctrl),
                   sampled_controls=len(checked)-len(tr), max_area_error=max_error,
                   inputs={p.name:digest(p) for p in (path,ep,vp)})
    (run/f'{tag}_qc.json').write_text(json.dumps(receipt,indent=2),encoding='utf-8')
    print(tag,len(tr),len(ctrl),round(max_error,5),flush=True)
    return receipt


def highd_lane_check():
    records=[]
    with zipfile.ZipFile(Path('dataset')/FILES['highD']) as archive:
        for rec in (1,12):
            prefix=f'data/{rec:02d}_'
            meta=pd.read_csv(archive.open(prefix+'recordingMeta.csv')).iloc[0]
            raw=pd.read_csv(archive.open(prefix+'tracks.csv'),engine='pyarrow',usecols=['id','frame','laneId','y','height'])
            d=pd.read_parquet(REAL/f'highD_{rec:02d}.parquet',filters=[('treat','=',True)])
            marks=np.array([float(y) for names in ['upperLaneMarkings','lowerLaneMarkings'] for y in meta[names].split(';')])
            lanes=np.searchsorted(marks,raw.y+raw.height/2,side='right')+1
            k=raw.set_index(['id','frame'])
            for r in d.itertuples(index=False):
                track=k.loc[r.old].reindex(range(r.frame-3,r.frame+4))
                assert track.loc[r.frame-1,'laneId'] != track.loc[r.frame,'laneId']
                centers=track.y+track.height/2
                source=int(track.loc[r.frame-1,'laneId']); target=int(track.loc[r.frame,'laneId'])
                line=marks[max(source,target)-2]
                cand=centers.index[(centers-line)*np.sign(target-source)>=0]
                if len(cand):
                    records.append(int(cand.min()-r.frame))
            print('highD',rec,'lane-center agreement',float(np.mean(lanes==raw.laneId)),flush=True)
    return dict(checked=len(records), offset_frames={int(i):records.count(i) for i in sorted(set(records))})


def main():
    p=argparse.ArgumentParser()
    p.add_argument('phase',choices=['pilot','batch'])
    p.add_argument('--workers',type=int,default=2)
    args=p.parse_args()
    (OUT/'runs').mkdir(parents=True,exist_ok=True)
    script=digest(__file__)
    if args.phase=='pilot':
        pilot_lane=highd_lane_check()
        assert pilot_lane['checked']>=100 and sum(v for k,v in pilot_lane['offset_frames'].items() if abs(k)<=1) >= .95*pilot_lane['checked']
        checks=[extract((arm,240)) for arm in ARMS]
        assert [v['events'] for v in checks]==[31,111] and all(v['accepted']>0 for v in checks)
        (OUT/'pilot_geometry.json').write_text(json.dumps(dict(script=script,lane=pilot_lane,runs=checks),indent=2),encoding='utf-8')
    else:
        gate=json.loads((OUT/'pilot_pass.json').read_text())
        assert gate['passed'] and gate['script']==script
        with ProcessPoolExecutor(args.workers) as pool:
            checks=list(pool.map(extract,[(a,s) for s in range(241,260) for a in ARMS]))
        (OUT/'batch_geometry.json').write_text(json.dumps(checks,indent=2),encoding='utf-8')


if __name__=='__main__':
    main()
