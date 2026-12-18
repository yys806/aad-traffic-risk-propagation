"""Restore effective HDM leaders from archived trajectories, without simulating."""
import argparse
import hashlib
import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from risk_distribution_002 import ARMS, ROAD_M, check_log, keyed_rows
from edi_metrics import DT, DRAC_TH, edi_excess, zone_mask
from sens_176 import TTCS
import hdm_core_v3 as h

OLD = Path("code/outputs/replay/0.0.2")
LOG = Path("code/outputs/migrated/batchlogs/final_accept20.jsonl")
K, END = 400, 6400
L, CAR = ROAD_M, h.P.L


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def event_frames(events, lane):
    """Start is a decision time. End frame is already in the target lane."""
    expected = set()
    frames = [[] for _ in range(len(lane))]
    duration = h.MobilParams().T_lc
    for e in events:
        i, a, b = (int(e[k]) for k in ("veh_id", "from_lane", "to_lane"))
        k = round(e["t_start"] / DT)
        stop = k + round(duration / DT)
        require(abs(k * DT - e["t_start"]) < 1e-9 and abs(b-a) == 1, e)
        require(np.all(lane[k:min(stop, END+1), i] == a), e)
        if stop <= END:
            require(e["t_end"] is not None and abs(e["t_end"]-stop*DT) < 1e-9
                    and lane[stop, i] == b, e)
            expected.add((stop, i))
        else:
            require(e["t_end"] is None, e)
        for f in range(k+1, min(stop, END+1)):
            frac = (f*DT-e["t_start"])/duration
            y = h.lane_center_y(a) + frac*(h.lane_center_y(b)-h.lane_center_y(a))
            frames[f].append((i, b, y))
    observed = {(int(k+1), int(i)) for k, i in np.argwhere(np.diff(lane, axis=0))}
    require(expected == observed, "event/lane transitions disagree")
    return frames


def legacy(x, v, lane, mod):
    # The archived sensitivity script uses raw x for sorting and a float64 gap.
    # A second pass changes only the periodic ordering and arithmetic precision.
    z = x.astype(float) % L if mod else x
    speed = v.astype(float) if mod else v
    order = np.argsort(lane.astype(float)*50000 + z, axis=1)
    a = np.arange(len(x))[:, None]
    sl = lane[a, order]
    nxt = np.roll(order, -1, axis=1)
    last = sl != lane[a, nxt]
    first = sl != np.roll(sl, 1, axis=1)
    require(np.all(last.sum(axis=1) == 3), "lane count")
    nxt[last] = order[first]
    leader = np.empty_like(order)
    leader[a, order] = nxt
    g = (z[a, leader]-z).astype(float)
    wrap = g < 0
    g[wrap] = (z[a, leader][wrap]+L)-z[wrap]
    g -= CAR
    dv = speed-speed[a, leader]
    valid = (g > 0) & (dv > 0)
    return (np.divide(g, dv, where=valid, out=np.full_like(g, np.inf)),
            np.divide(dv**2, 2*g, where=valid, out=np.zeros_like(g)))


def half_ulp(a):
    return np.spacing(np.abs(a).astype(np.float32)).astype(float)*0.5


def risks(g, dv):
    ok = (dv > 0) & (g > 0)
    return (np.divide(dv**2, 2*g, where=ok, out=np.zeros_like(g)),
            np.divide(g, dv, where=ok, out=np.full_like(g, np.inf)))


def restore(x, v, lane, frames, k, sample):
    active = np.zeros(len(lane), bool)
    target = np.full(len(lane), -1)
    y = np.zeros(len(lane))
    for i, b, yy in frames[k]:
        require(not active[i], "nested lane change")
        active[i], target[i], y[i] = True, b, yy
    extras = h._collect_intrusion_extras(y, active, lane, target, 3, h.LANE_WIDTH, h.VEH_WIDTH)
    idx = h.build_lane_index(x, lane, n_lanes=3, effective_extra=extras, period=L)
    d, t, gap, j = h.compute_frame_risk_multilane(x, v, idx, active, lane, target, period=L)
    if sample:
        slow = h.build_lane_index(x, lane, n_lanes=3, effective_extra=extras, period=L, _no_fast=True)
        ref = h.compute_frame_risk_multilane(x, v, slow, active, lane, target, period=L, _no_fast=True)
        require(all(np.array_equal(p, q) for p, q in zip((d,t,gap,j), ref)), f"scalar at {k}")
    # Keep the other candidate, even when DRAC selects the original leader.
    alt = j.copy()
    for i, b, _ in frames[k]:
        p, q = idx.get_leader(i), idx.get_leader(i, lane_id=b)
        require(p is not None and q is not None and j[i] in (p,q), "candidate mismatch")
        alt[i] = q if j[i] == p else p
    return d, t, j, alt, active


def one(job):
    row, path, ref, base, out = job
    check_log(row, ref)
    tag = path.stem
    ep = path.with_name(tag+"_events.json")
    events = json.loads(ep.read_text(encoding="utf-8"))
    require(len(events) == row["n_lc_events"] and row["contact"] == 0, tag)
    with np.load(path, allow_pickle=False) as z:
        x, v, lane, saved = (z[key] for key in ("x","v","lane","drac"))
    require(all(a.shape == (END+1,709) and np.isfinite(a).all() for a in (x,v,lane,saved)), tag)
    require(x.max() < 50000 and x.min() >= 0 and (saved >= 0).all(), "trajectory bounds")
    frames = event_frames(events, lane)
    mask = zone_mask(x, float(x[K,0]), L)
    mask[:,0] = False
    mask[:K+1] = False
    f, car = np.nonzero(mask)
    d = saved[mask].astype(float)
    w = edi_excess(d)
    require(len(f) == base["zone_frames"] and (d > DRAC_TH).sum() == base["thresholds"]["3.4"]
            and abs(w.sum()*DT - base["edi"]) < 1e-7, "0.0.2 totals")
    out_data = dict(frame=f.astype(np.int16), car=car.astype(np.int16), d=d)
    old_counts = {}
    for mod in (False,True):
        tt, dd = legacy(x[K:],v[K:],lane[K:],mod)
        out_data["discrete" if mod else "raw"] = tt[f-K,car]
        if mod:
            out_data["discrete_d"] = dd[f-K,car]
        else:
            om = ((x[K,0].item()-x[K:,1:]) % L)
            ot = tt[:,1:][(om>400) & (om<=1500)]
            old_counts = {str(t): int((ot<t).sum()) for t in TTCS}
        del tt, dd
    hd = np.empty(len(f))
    ht = np.empty(len(f))
    leaders = np.empty((len(f),2), dtype=np.int16)
    lc = np.empty(len(f), bool)
    nsample = 0
    start = 0
    for k in range(K+1, END+1):
        stop = start + int(mask[k].sum())
        sample = k in (K+1, END) or k % 251 == 0 or (k % 71 == 0 and frames[k])
        nsample += int(bool(sample))
        dr, tt, j, alt, active = restore(x[k].astype(float),v[k].astype(float),lane[k],frames,k,sample)
        sl = slice(start,stop)
        i = car[sl]
        hd[sl], ht[sl], lc[sl] = dr[i], tt[i], active[i]
        leaders[sl,0], leaders[sl,1] = j[i], alt[i]
        start = stop
    require(np.all(leaders >= 0), "missing front vehicle")
    # Quantization envelope for both candidate pairs, conditional on the ordering.
    xx, vv = x[f,car].astype(float), v[f,car].astype(float)
    low_d, high_d = np.zeros_like(d), np.zeros_like(d)
    low_t, high_t = np.full_like(d,np.inf), np.full_like(d,np.inf)
    for col in range(2):
        j = leaders[:,col]
        xf, vf = x[f,j].astype(float), v[f,j].astype(float)
        g, dv = (xf-xx)%L-CAR, vv-vf
        ge, ve = half_ulp(xf)+half_ulp(xx), half_ulp(vf)+half_ulp(vv)
        require((g-ge > 0).all(), "nonpositive candidate gap")
        dl, tu = risks(g+ge,dv-ve)
        du, tl = risks(g-ge,dv+ve)
        low_d, high_d = np.maximum(low_d,dl), np.maximum(high_d,du)
        low_t, high_t = np.minimum(low_t,tl), np.minimum(high_t,tu)
        dr, tt = risks(g,dv)
        if col == 0:
            require(np.array_equal(dr,hd), "DRAC leader")
            out_data.update(g=g,dv=dv,td=tt)
        else:
            require(np.array_equal(np.minimum(out_data["td"],tt),ht), "TTC candidate")
            different = tt < out_data["td"]
    bad = (d < low_d-half_ulp(d)-1e-11) | (d > high_d+half_ulp(d)+1e-11)
    if bad.any():
        b = np.flatnonzero(bad)[:5]
        raise ValueError((tag,int(bad.sum()),f[b],car[b],d[b],hd[b],low_d[b],high_d[b]))
    out_data.update(t=ht, lo=low_t, hi=high_t, lc=lc, different=different,
                    leader=leaders[:,0], tleader=np.where(different,leaders[:,1],leaders[:,0]))
    info = dict(tag=tag,arm=row["arm"],seed=row["seed"],contact=row["contact"],
                n=len(f), events=len(events),open_events=sum(e["t_end"] is None for e in events),
                lc=int(lc.sum()),different=int(different.sum()),finite=int(np.isfinite(ht).sum()),
                old_counts=old_counts,edi=float(w.sum()*DT),reconstructed_edi=float(edi_excess(hd).sum()*DT),
                high=int((d>DRAC_TH).sum()),high_flips=int(((d>DRAC_TH)!=(hd>DRAC_TH)).sum()),
                max_abs_d=float(np.max(np.abs(hd-d))),outside_bounds=int(bad.sum()),
                scalar_frames=nsample,threshold_ambiguous={str(t):int(((low_t<t)&(high_t>=t)).sum()) for t in TTCS},
                npz_sha=sha(path),events_sha=sha(ep),script_sha=sha(Path(__file__)))
    dest = out/(tag+".npz")
    np.savez(dest,**out_data)
    info["recovered_sha"] = sha(dest)
    (out/(tag+".json")).write_text(json.dumps(info,indent=2),encoding="utf-8")
    print(tag,len(f),info["max_abs_d"],info["different"],flush=True)
    return info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage",choices=["pilot","batch"],required=True)
    ap.add_argument("--out",type=Path,required=True)
    ap.add_argument("--workers",type=int,default=2)
    a = ap.parse_args()
    pilot = a.stage=="pilot"
    folder = "pilot" if pilot else "batch"
    if not pilot:
        prior = json.loads((a.out/"pilot.json").read_text(encoding="utf-8"))
        require({r["tag"] for r in prior} == {"A0_240","V2A1_240"} and
                all(r["script_sha"] == sha(Path(__file__)) and r["outside_bounds"]==0 for r in prior),
                "check pilot first")
    dest = a.out/"frames"
    dest.mkdir(parents=True,exist_ok=True)
    old = json.loads((OLD/"analysis/summary.json").read_text(encoding="utf-8"))
    base = {(r["arm"],r["seed"]):r for r in old["runs"]}
    refs = keyed_rows([LOG])
    rows = keyed_rows([OLD/folder/"batch.jsonl"])
    require(set(rows)=={(arm,s) for arm in ARMS for s in ([240] if pilot else range(241,260))},folder)
    jobs=[(*rows[k],refs[k][0],base[k],dest) for k in sorted(rows,key=lambda k:(k[1],k[0]))]
    with ProcessPoolExecutor(a.workers) as pool:
        records=list(pool.map(one,jobs))
    (a.out/(folder+".json")).write_text(json.dumps(records,indent=2),encoding="utf-8")


if __name__=="__main__":
    main()
