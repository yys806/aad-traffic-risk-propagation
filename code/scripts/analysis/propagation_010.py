"""Reuse accepted trajectories for Y5.4.1. No simulation is invoked here."""
import argparse
from collections import Counter
from pathlib import Path
import json
import platform
import subprocess
import traceback

import numpy as np
import pandas as pd

from edi_metrics import DT, DRAC_TH, edi_excess
from paired_statistics import estimate
from physical_arrival import first_action, first_divergence
from risk_crosscheck_003 import event_frames, sha
from run_controller_007 import cached, file_write, read

REPLAY = Path("code/outputs/replay")
MIGRATED = REPLAY.parent / "migrated"
OUT = REPLAY / "0.1.0"
PHYS = OUT / "physical_s240"
PERIOD, K, LAST, N = 15000., 400, 6400, 709
ARMS = ("A0", "V2A1")
LABELS = ("main", "delay09")
EDGES = np.array([400., 750., 1100., 1500.])
TH = (1., 1.5, 2.)
FIELDS = ("exposure", "edi", "high", "uncapped", "saturated", *(
    f"{name}_{q:g}" for q in TH for name in ("tet", "tit")))
TOLS = (.01, .05, .1, .5)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def near(a, b, tol=1e-8):
    np.testing.assert_allclose(a, b, rtol=0, atol=tol)


def scalar_int(x):
    return int(np.asarray(x).item())


def tick(t):
    k = round(t / DT)
    near(t, k * DT, 1e-9)
    return k


def signed(anchor, x):
    return (anchor - np.asarray(x, dtype=float) + PERIOD/2) % PERIOD - PERIOD/2


def watch_input(inputs, p):
    if str(p) not in inputs:
        inputs[str(p)] = sha(p)
    return inputs[str(p)]


def side(p, suff):
    return p.with_name(p.stem + suff)


def read_ledger(paths, inputs):
    records = {}
    for p in paths:
        watch_input(inputs, p)
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            r = json.loads(line)
            key = (r["arm"], r["seed"])
            require(key not in records and not r.get("error"), (p, key))
            records[key] = r
    return records


def load_trajectory(case, arm, seed, inputs, accepted):
    name = f"{arm}_{seed}"
    p = cached(seed, arm) if case == "main" else REPLAY / "0.0.6" / case / f"{name}.npz"
    ep, lp = side(p, "_events.json"), side(p, "_v2log.json")
    for f in (p, ep, lp):
        watch_input(inputs, f)
    rows, logs = read(ep), read(lp)
    with np.load(p, allow_pickle=False) as data:
        x, v, lane, d = (data[k] for k in ("x", "v", "lane", "drac"))
    require(all(a.shape == (LAST+1, N) and np.isfinite(a).all() for a in (x, v, lane, d)), p)
    structure = event_frames(rows, lane)
    for e in rows:
        k, i = tick(e["t_start"]), e["veh_id"]
        near(x[k,i], e["x_start"], float(np.spacing(x[k,i]))/2 + 1e-10)
    anchor = float(x[K, 0])
    distance = signed(anchor, x)
    mask = (distance > 400) & (distance <= 1500)
    mask[:K+1] = False
    mask[:,0] = False
    f, i = np.nonzero(mask)
    d0 = d[f, i].astype(float)
    if case == "main":
        detail = REPLAY / "0.0.3" / "frames" / p.name
        info = read(detail.with_suffix(".json"))
        for q in (detail, detail.with_suffix(".json")):
            watch_input(inputs, q)
        require(inputs[str(p)] == info["npz_sha"] and inputs[str(ep)] == info["events_sha"]
                and inputs[str(detail)] == info["recovered_sha"], name)
        with np.load(detail, allow_pickle=False) as z:
            for key, expected in (("frame", f), ("car", i), ("d", d0)):
                require(np.array_equal(z[key], expected), (name, key))
            t = z["t"]
        row = accepted.loc[(arm, seed)]
        require(int(row.zone / DT + .5) == len(f), name)
        meta = None
    else:
        detail, receipt = side(p, "_detail.npz"), side(p, "_run.json")
        for q in (detail, receipt):
            watch_input(inputs, q)
        meta = read(receipt)
        require(meta["seed"] == seed and meta["arm"] == arm and len(rows) == meta["n_lc_events"], name)
        with np.load(detail, allow_pickle=False) as z:
            near(float(z["tau"]), .9)
            t = z["ttc"][f,i].astype(float)
        row = accepted.loc[(case, arm, seed)]
        require(int(row.exposure / DT + .5) == len(f), name)
    require((t > 0).all(), (name, "TTC"))
    # Independent scalar sums from the accepted masks and the validated TTC series.
    weights = [np.ones(len(f)), edi_excess(d0), d0 > DRAC_TH, np.maximum(d0 - DRAC_TH, 0), d0 >= 9.]
    weights += [w for q in TH for w in (t < q, np.maximum(q - t, 0.))]
    direct = np.array([np.sum(w, dtype=float)*DT for w in weights])
    refs = [row.zone if case == "main" else row.exposure, row.edi,
            row.high if case == "main" else row.high_time,
            row.tidrac if case == "main" else row.uncapped]
    keys = [f"{n}_{q:g}" if case == "main" else f"{n}{q:.1f}" for q in TH for n in ("tet", "tit")]
    near(direct[:4], refs)
    near(direct[5:], [row[key] for key in keys])
    tile = np.searchsorted(EDGES[1:], distance[f, i], side="left")
    l = lane[f,i].astype(int)
    require(np.all((l >= 0) & (l < 3)), name)
    idx = f*9 + 3*tile + l
    cube = np.stack([np.bincount(idx, weights=w, minlength=(LAST+1)*9).reshape(LAST+1,3,3)
                     for w in weights], axis=-1) * DT
    near(cube.sum(axis=(0,1,2)), direct)
    return dict(x=x,v=v,lanes=lane,events=rows,logs=logs,dist=distance,anchor=anchor,
                risk=cube,mask=mask,direct=direct,contact=int(row.get("contact", 0)),
                meta=meta, active_frames=sum(bool(f) for f in structure))


def relate_actions(a, v, case, seed, meta):
    x, lanes = v["x"], v["lanes"]
    require(not a["logs"] and all("msg_t_recv" not in e for e in a["events"]), (case,seed))
    require(all(np.array_equal(a[k][:K+1], v[k][:K+1]) for k in ("x", "v", "lanes")), (case,seed))
    ev = v["events"]
    marked = [e for e in ev if "msg_t_recv" in e]
    require(marked and {tick(e["msg_t_recv"]) for e in marked} == {K+1}, seed)
    src = marked[0]["msg_x_src"]
    near(x[K-1,0], src, float(np.spacing(x[K-1,0]))/2 + 1e-10)
    require(all(e["msg_x_src"]==src and tick(e["msg_t_allow"]) == K+21 for e in marked), seed)
    rx_d = signed(src, x[K])
    rx = set(map(int,np.flatnonzero((rx_d > 0)&(rx_d <= 1500)&(lanes[K] == lanes[K,0]))))-{0}
    require(len(rx) == meta["adoption"]["n_rx"] == meta["adoption"]["n_adopted"]
            and meta["adoption"]["n_rejected"] == 0, (case,seed,len(rx),meta["adoption"]))
    logs = {q["vid"]:q for q in v["logs"]}
    require(len(logs) == len(v["logs"]) and set(logs) <= rx
            and {e["veh_id"] for e in marked} <= rx, seed)
    # An archived triggered event has all-zero MOBIL bookkeeping. The natural path
    # must pass the positive incentive threshold. Verify those two fingerprints.
    controlled, natural = {}, []
    for e in ev:
        is_trigger = all(e[k] == 0. for k in ("gain_self","gain_other","incentive","a_new_follower"))
        if is_trigger:
            i = e["veh_id"]
            require(i not in controlled and i in logs and logs[i]["kind"]=="lc"
                    and e["t_start"]+1e-9 >= logs[i]["t"]+1
                    and "msg_t_recv" in e, (case,seed,e))
            controlled[i] = e
        else:
            require(e["incentive"] > .2, (case,seed,e))
            natural.append(e)
    require(all(e["incentive"] > .2 for e in a["events"]), seed)
    ledger = []
    for i in sorted(rx):
        q, e = logs.get(i), controlled.get(i)
        item = dict(case=case,seed=seed,vid=i,rx_s=(K+1)*DT,rx_dist=float(rx_d[i]),rx_lane=int(lanes[K,i]),
                    request_kind=q["kind"] if q else None,request_s=q["t"] if q else None,
                    earliest_lc_s=q["t"]+1. if q and q["kind"]=="lc" else None,
                    cancel_s=None, start_s=None, start_dist=None, from_lane=None, to_lane=None,
                    end_s=None, fallback_s=None, fallback_applied=None, status="received_no_log")
        if q:
            k = tick(q["t"])
            D = (src - 3.18 * (q["t"] - K*DT) - float(x[k-1,i])) % PERIOD
            near(q["D"], D, float(np.spacing(x[k-1,i]))/2 + 1e-9)
            item.update(request_dist=float(v["dist"][k-1,i]),request_lane=int(lanes[k-1,i]))
            require(lanes[k-1,i] == lanes[K,0], (seed, i, q))
            if q["kind"] == "lc":
                near(q["eta"], D/(float(v["v"][k-1,i])+3.18), 4e-5)
                require(q["eta"] <= 20., q)
                item["status"] = "logged_no_matched_start"
            elif q["kind"] == "fb":
                speed = v["v"]
                observed = (float(speed[k,i])-float(speed[k-1,i]))/DT
                baseline = (float(a["v"][k,i])-float(a["v"][k-1,i]))/DT
                eps = sum(float(np.spacing(vv)) for vv in (speed[k-1,i],speed[k,i],
                           a["v"][k-1,i],a["v"][k,i]))/DT + 1e-12
                common_history = all(np.array_equal(a[m][:k], v[m][:k]) for m in ("x", "v", "lanes"))
                binds = common_history and abs(observed-q["a"]) < eps and baseline-observed > eps
                item.update(status="fallback_applied_confirmed" if binds else "fallback_logged_only",
                            fallback_s=q["t"],fallback_applied=bool(binds),fallback_a=q["a"],
                            fallback_observed=observed,fallback_base=baseline,
                            fallback_common_history=bool(common_history))
            else:
                raise ValueError(q)
        if e:
            k = tick(e["t_start"])
            item.update(status="trigger_start_confirmed",start_s=e["t_start"],
                        start_dist=float(signed(v["anchor"],e["x_start"])),from_lane=e["from_lane"],
                        to_lane=e["to_lane"],end_s=e["t_end"])
            require(lanes[k,i]==e["from_lane"], e)
        ledger.append(item)
    hist = first_action(ev, a["events"], v["anchor"])
    starts = [r for r in ledger if r["start_s"] is not None]
    zone_lc = [r for r in starts if 400 < r["start_dist"] <= 1500]
    zone_fb = [r for r in ledger if r["fallback_applied"] and 400 < r["request_dist"] <= 1500]
    return ledger, dict(
        seed=seed,case=case,event_s=K*DT,rx_s=(K+1)*DT,n_rx=len(rx),
        requests_lc=sum(q["kind"]=="lc" for q in logs.values()),n_trigger_starts=len(starts),
        n_zone_starts=len(zone_lc),n_natural=len(natural),
        n_starts_other_origin=sum(r["from_lane"] != lanes[K,0] for r in starts),
        fb_logs=sum(q["kind"]=="fb" for q in logs.values()),
        n_confirmed_fallback=sum(bool(r["fallback_applied"]) for r in ledger),
        first_confirmed_fallback_s=min((r["fallback_s"] for r in ledger if r["fallback_applied"]),default=None),
        first_trigger_lc_s=min((r["start_s"] for r in starts),default=None),
        first_zone_lc_s=min((r["start_s"] for r in zone_lc),default=None),
        first_zone_direct_s=min([r["start_s"] for r in zone_lc]+[r["fallback_s"] for r in zone_fb],default=None),
        first_historical_qualifying_lc_s=hist["t"] if hist else None,
        historical_candidate_is_trigger=bool(hist and any(r["start_s"] == hist["t"] and r["vid"] == hist["veh"]
                                                         for r in starts)),
        contact_a=a["contact"],contact_v=v["contact"],
        physical_status="no_matched_reference")


def values(s):
    row = dict(zip(FIELDS, map(float,s)))
    for fld in ("edi", "high", *(k for k in FIELDS if k.startswith(("tet_", "tit_")))):
        row[f"{fld}_rate"] = (row[fld]/row["exposure"] if row["exposure"] else None)
    row["excess_mean"] = row["edi"]/row["high"] if row["high"] else None
    return row


def measures(a,b):
    av, bv = values(a), values(b)
    return {f"{k}_{suffix}": v for suffix, book in (("a",av),("v",bv)) for k,v in book.items()} | {
        f"{k}_diff": bv[k]-av[k] if av[k] is not None and bv[k] is not None else None for k in av}


def get_time_table(s):
    a, v = s
    diff = (v-a).sum(axis=(1,2))
    first = {}
    for name in ("edi","tet_2"):
        z = diff[:,FIELDS.index(name)]
        for key, mask in (("any", abs(z)>1e-9),("positive", z>1e-9),("negative", z<-1e-9)):
            f = np.flatnonzero(mask)
            first[f"first_{name}_{key}_s"] = float(f[0]*DT) if len(f) else None
        final = z.sum()
        end_sign = np.sign(final)
        # Earliest complete 5 s bin with the full-window sign.
        five_s = z[K+1:LAST+1].reshape(-1,100).sum(axis=1)
        f = np.flatnonzero(end_sign*five_s > 1e-9)
        first[f"first_5s_{name}_finalsign_end"] = float(25.+5.*f[0]) if len(f) else None
        first[f"pre80_{name}"] = float(z[K+1:1601].sum())
    return first


def aggregate_windows(s, case, seed):
    cells = []
    cube = s[:,K+1:].reshape(2,60,100,3,3,len(FIELDS)).sum(axis=2)
    near(cube.sum(axis=(1,2,3)),s.sum(axis=(1,2,3)))
    for n in range(60):
        for d in range(3):
            for l in range(3):
                cells.append(dict(seed=seed,case=case,start_s=20.+5*n,end_s=25.+5*n,
                                  lower_m=EDGES[d],upper_m=EDGES[d+1],lane=l,
                                  **measures(*cube[:,n,d,l])))
    return cells


def phase(s, timeline):
    # The event-index window starts at frame 401. Both split frames belong to
    # the following segment. Preserve an empty interval if detection comes first.
    t0 = timeline["first_zone_direct_s"]
    tp = timeline["physical_s"]
    p = tick(tp)
    c = p if t0 is None else min(tick(t0),p)
    ends = [K+1,c,p,LAST+1]
    require(ends == sorted(ends), ends)
    results, intervals = [], []
    for j,(lo,hi) in enumerate(zip(ends,ends[1:])):
        data = s[:,lo:hi].sum(axis=(1,2,3))
        intervals.append(data)
        results.append(dict(segment=j+1,first_frame=lo,end_frame_exclusive=hi,first_s=lo*DT,
                            end_exclusive_s=hi*DT,frames=hi-lo,**measures(*data)))
    near(np.sum(intervals,axis=0), s.sum(axis=(1,2,3)))
    return results


def historical(inputs):
    p,q = (MIGRATED/x for x in ("phys_arrival_40.json","phys_arrival_threshold_sens.json"))
    for f in (p,q):
        watch_input(inputs,f)
    r = pd.DataFrame(read(p)["rows"]).set_index("seed")
    ss = pd.DataFrame(read(q)).set_index("seed")
    require(r.index.tolist()==ss.index.tolist()==list(range(260,300)), "historical seeds")
    near(r.t_physical, ss["t0.01"])
    near(r.t_physical-r.t_start,r.lead_time)
    require((r.lead_time>.1).all() and not r.phys_censored.any(), "historical clock")
    agg = []
    for tol in TOLS:
        t = ss[f"t{tol:g}"]
        require(t.notna().all(), tol)
        d = t-r.t_start
        agg.append(dict(tol=tol,n=len(t),early=int((d>.1).sum()),
                        t_median=float(t.median()),lead_median=float(d.median()),
                        lead_min=float(d.min()),lead_max=float(d.max())))
    clean = r[r.contact==0]
    segments = np.stack(clean.seg_delta)
    near(segments.sum(axis=1),clean.edi_v_full-clean.edi_a_full)
    r.drop(columns=["seg_delta","seg_time"]).join(ss).to_csv(OUT/"historical_clocks.csv")
    return dict(archived_comparison="historical_1.5.0",n=40,
                contacts=r.index[r.contact>0].astype(int).tolist(),clean_n=len(clean),
                start_median=float(r.t_start.median()), threshold_checks=agg,
                phase_mean=segments.mean(axis=0).tolist(), phase_median=np.median(segments,axis=0).tolist(),
                pre_action_phase_max_abs=float(np.max(np.abs(segments[:,0]))),
                full_delta_mean=float(segments.sum(axis=1).mean()),
                archived_pre_max_definition_not_reused=True)


def physical(timeline,s,a,v,inputs):
    proof = PHYS/"verification.json"
    if not proof.exists():
        return []
    watch_input(inputs,proof)
    r = read(proof)
    require(r.get("verified") and r.get("seed")==240, "physical integrity")
    for p,h in r["inputs"].items():
        require(watch_input(inputs,Path(p))==h, p)
    timeline.update(physical_status=r["regional_status"],physical_s=r["regional"]["t"],
                    physical_car=r["regional"]["veh"],physical_dist=r["regional"]["dist"],
                    physical_global_s=r["global_1cm"]["t"],physical_source_s=r["source_velocity"]["t"],
                    physical_t005=r["thresholds"]["0.05"]["t"],
                    physical_t01=r["thresholds"]["0.1"]["t"],
                    physical_t05=r["thresholds"]["0.5"]["t"])
    if r["regional_status"]!="observed":
        return []
    tech = []
    for tol in TOLS:
        t = r["thresholds"][str(tol)]
        if not t["censored"]:
            rows = phase(s,timeline | {"physical_s":t["t"]})
            tech.extend(dict(seed=240,case="main",arrival_tol_m=tol,**m) for m in rows)
    return tech


def contrast(totals):
    columns = ["edi","edi_rate","exposure","high","high_rate","excess_mean","uncapped",
               *[f"{k}_{q:g}{r}" for q in TH for k in ("tet","tit") for r in ("","_rate")]]
    res = []
    for case, g in totals.groupby("case"):
        for m in columns:
            pairs = [dict(seed=int(row.seed),a=row[f"{m}_a"],b=row[f"{m}_v"],
                          contact_a=row.contact_a,contact_b=row.contact_v) for _,row in g.iterrows()
                     if pd.notna(row[f"{m}_a"]) and pd.notna(row[f"{m}_v"])]
            if len(pairs) < 2:
                continue
            re = estimate(pairs)
            valid = g[(g.contact_a==0)&(g.contact_v==0)][f"{m}_diff"].dropna()
            if not len(valid):
                continue
            res.append(dict(case=case,metric=m,n=len(valid),positive=int((valid>0).sum()),
                            negative=int((valid<0).sum()),equal=int((valid==0).sum()),
                            mean=float(valid.mean()),median=float(valid.median()),min=float(valid.min()),
                            max=float(valid.max()),lo=re["diff_ci_pct"][0],hi=re["diff_ci_pct"][1]))
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("stage",choices=("pilot","batch"))
    args = ap.parse_args()
    OUT.mkdir(parents=True,exist_ok=True)
    inputs = {}
    try:
        if args.stage=="batch":
            p=OUT/"pilot.json"
            require(read(p)["passed"], "pilot")
            require(read(p)["script"]==sha(Path(__file__)), "pilot script drift")
            watch_input(inputs,p)
        p,q = REPLAY/"0.0.3"/"runs.csv", REPLAY/"0.0.6"/"metrics.csv"
        for f in (p,q):
            watch_input(inputs,f)
        accepted = {"main":pd.read_csv(p).set_index(["arm","seed"]),
                    "delay09":pd.read_csv(q).set_index(["case","arm","seed"])}
        ledger = read_ledger([cached(240).parent/"batch.jsonl",cached(241).parent/"batch.jsonl"],inputs)
        seeds = [240] if args.stage=="pilot" else list(range(240,260))
        clocks, actions, tiles, totals, phases, curves = [],[],[],[],[],[]
        old = historical(inputs)
        for seed in seeds:
            for case in LABELS:
                a,v = (load_trajectory(case,arm,seed,inputs,accepted[case]) for arm in ARMS)
                for arm,r in zip(ARMS,(a,v)):
                    ref=ledger[arm,seed] if case=="main" else r["meta"]
                    require(len(r["events"]) == ref["n_lc_events"] and r["contact"] == ref["contact"], (case,seed,arm))
                    near(r["direct"][1],ref["edi_far"],.004)
                book, t = relate_actions(a,v,case,seed,ledger["V2A1",seed] if case=="main" else v["meta"])
                s = np.stack((a["risk"],v["risk"]))
                require(s.shape == (2,LAST+1,3,3,len(FIELDS)), seed)
                t.update(get_time_table(s))
                if case=="main" and seed==240:
                    phases.extend(physical(t,s,a,v,inputs))
                clocks.append(t)
                actions.extend(book)
                tiles.extend(aggregate_windows(s,case,seed))
                totals.append(dict(case=case,seed=seed,contact_a=t["contact_a"],contact_v=t["contact_v"],
                                   **measures(a["direct"],v["direct"])))
                curves.append(s.sum(axis=(2,3)))
                print(case,seed,round(totals[-1]["edi_diff"],5),t["first_zone_direct_s"],
                      t["first_edi_any_s"],t["physical_status"],flush=True)
        tables=dict(clocks=clocks,actions=actions,tiles=tiles,totals=totals,physical_phases=phases,
                    estimates=contrast(pd.DataFrame(totals)))
        outputs={}
        for name, data in tables.items():
            p = OUT/f"{args.stage}_{name}.csv"
            pd.DataFrame(data).to_csv(p,index=False)
            outputs[str(p)] = sha(p)
        p = OUT/f"{args.stage}_curves.npz"
        np.savez_compressed(p,cases=np.array([r["case"] for r in clocks]),
                            seeds=np.array([r["seed"] for r in clocks]),values=np.stack(curves),
                            metrics=np.array(FIELDS))
        outputs[str(p)] = sha(p)
        file_write(OUT/f"{args.stage}.json",dict(passed=True,input_sha256=inputs,
                   script=sha(Path(__file__)),outputs=outputs,historical=old,
                   n_seeds=len(seeds),cases=LABELS,n_runs=len(totals)*2,
                   n_physical=sum(t["physical_status"]=="observed" for t in clocks),
                   python=platform.python_version(),np=np.__version__,pd=pd.__version__,
                   git=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip()))
    except Exception:
        file_write(OUT/f"{args.stage}_failure.json",dict(error=traceback.format_exc(),
                   script=sha(Path(__file__)),inputs_checked=inputs))
        raise


if __name__=="__main__":
    main()
