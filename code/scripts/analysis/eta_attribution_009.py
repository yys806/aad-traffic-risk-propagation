"""Trace the accepted ETA arms and reconcile vehicle, space and time ledgers."""

import argparse
from itertools import permutations
from pathlib import Path

import numpy as np
import pandas as pd

from controller_results_007 import time_risk
from edi_metrics import DRAC_CAP, DRAC_TH, DT, edi_excess, zone_mask
from origin_scope_008 import OUT as ACCEPTED
from run_controller_007 import file_write, hashfile, read

OUT = ACCEPTED.parent.parent / "0.0.9"
ARMS = ("L2", "L3", "B1L2", "B1L3")
PAIRS = (("L2", "L3"), ("B1L2", "B1L3"))
SEEDS = range(240, 260)
PERIOD = 15000.0
VEHICLES = 709
ANCHOR = 400
TIMES = np.array([20, 50, 80, 146, 200, 260, 320.05])
DISTANCES = np.array([400., 750., 1100., 1500.])
TOL = 1.e-7


def sidecar(path, suffix):
    return path.with_name(path.stem + suffix)


def signed_distance(anchor, x):
    return (anchor-x+PERIOD/2) % PERIOD-PERIOD/2


def same(actual, expected, atol=TOL):
    np.testing.assert_allclose(actual, expected, atol=atol, rtol=0)


def source_tables():
    checked = read(ACCEPTED / "final_checks.json")
    assert checked["verified"] and checked["off_target"] == 0
    items = {}
    for name in ("index", "metrics", "people", "states", "actions", "contact_pairs"):
        file = ACCEPTED / f"{name}.csv"
        assert hashfile(file) == checked["artifacts"][file.name], file
        frame = pd.read_csv(file)
        items[name] = frame[frame.arm.isin(ARMS)].set_index(["arm", "seed"]).sort_index()
    return items


def check_actions(arm, seed, row, book, states, detail, trajectory, path, receipt):
    x, v, lane = trajectory
    action = read(sidecar(path, "_actions.json"))
    received = pd.DataFrame(action["received"]).set_index("vid")
    assert received.index.is_unique and book.vid.is_unique
    book = book.set_index("vid")
    assert sorted(received.index) == sorted(book.index)
    same(received.loc[book.index, "t"], book.t)
    assert received.rejection.isna().all()
    orders = {i["vid"]: i for i in action["requests"]}
    done = {i["veh_id"]: i for i in action["completed_or_started"]}
    cancelled = {i["vid"]: i for i in receipt["cancelled"]}
    expired = {i["vid"]: i for i in receipt.get("origin_expired", [])}
    pending = set(receipt["lc_pending"])
    groups = [set(done), set(cancelled), set(expired), pending]
    assert sum(map(len, groups)) == len(set.union(*groups)) == len(orders)
    assert set.union(*groups) == set(orders) and set(orders) <= set(book.index)
    assert (len(orders), len(done)) == (receipt["n_orders"], receipt["n_msg_lc"])
    assert (len(orders), len(done), len(expired)) == (row.issued, row.started, row.expired)
    assert all(orders[i]["eta"] <= 20 for i in orders) if arm.endswith("L2") else True
    assert states.set_index(["vid", "stage"]).index.is_unique
    states = states.set_index(["vid", "stage"])
    clock = np.arange(len(x))*DT
    for i, person in book.iterrows():
        assert (i in orders, i in done, i in cancelled, i in expired, i in pending) == (
            person.issued, person.started, person.revoked, person.origin_expired, person.pending)
        s = states.loc[i, "rx"]
        same((s.x, s.v), (x[ANCHOR,i], v[ANCHOR,i]))
        assert s.k == ANCHOR and lane[ANCHOR,i] == 0
        if i in orders:
            o = orders[i]
            k = round(o["t"]/DT)-1
            s = states.loc[i, "order"]
            distance = (x[399,0]-3.18*(o["t"]-20)-x[k,i]) % PERIOD
            same((person.order_s, person.order_eta, person.order_D, s.x, s.v),
                 (o["t"], distance/(v[k,i]+3.18), distance, x[k,i], v[k,i]))
            assert lane[k,i] == s.lane == 0 and s.k == k
        if i in expired:
            e = expired[i]
            assert lane[e["frame"],i] == e["now"] != e["orig"] == 0
            same(e["time"], person.cancel_s)
        if i in cancelled:
            same(cancelled[i]["time"], person.cancel_s)
        if i in done:
            event = done[i]
            k = round(event["t_start"]/DT)
            s = states.loc[i, "start"]
            distance = (x[ANCHOR,0]-event["x_start"]) % PERIOD
            assert event["from_lane"] == lane[k,i] == 0 and event["to_lane"] == 1
            assert s.k == k and bool(person.in_zone) == (400 < distance <= 1500)
            assert person.wait_s >= 1-1.e-9
            same((person.start_s, person.dist, person.wait_s, s.x, s.v),
                 (clock[k], distance, clock[k]-orders[i]["t"], x[k,i], v[k,i]))
    f, i = detail["request_frame"], detail["request_vid"]
    hdm, exe, command = [detail[name] for name in ("a_hdm", "a_exec", "a_msg")]
    same(exe, np.minimum(hdm, command), 1.e-12)
    increment = np.where(exe < hdm-1.e-12, (hdm-exe)*DT, 0.)
    dose = np.bincount(f, weights=increment, minlength=len(x))
    dose_by_vehicle = np.bincount(i, weights=increment, minlength=VEHICLES)
    same(dose_by_vehicle[book.index], book.impulse)
    same(dose.sum(), row.dose)
    same(dose.sum(), action["observation"]["impulse_mps"])
    events = read(sidecar(path, "_events.json"))
    event_keys = {(e["veh_id"], e["t_start"]) for e in events}
    assert len(event_keys) == len(events) and all((i, e["t_start"]) in event_keys for i,e in done.items())
    return book, dose, events, action


def product_decomposition(left, right):
    """Exact three-factor Shapley accounting. A zero high tail has zero excess."""
    acc = np.zeros(3)
    for order in permutations(range(3)):
        a = right.copy()
        for key in order:
            prev = a.prod()
            a[key] = left[key]
            acc[key] += (a.prod()-prev)/6
    same(acc.sum(), left.prod()-right.prod())
    return acc


def load_arm(arm, seed, inputs):
    idx = inputs["index"].loc[(arm,seed)]
    path = Path(idx.path)
    files = [path, Path(idx.receipt)] + [sidecar(path, s) for s in (
        "_detail.npz", "_decisions.npz", "_actions.json", "_events.json")]
    hashes = {str(f):hashfile(f) for f in files}
    assert hashes[str(path)] == idx.sha256 and hashes[idx.receipt] == idx.receipt_hash
    receipt = read(Path(idx.receipt))
    assert all(hashes[str(f)] == receipt["saved"][f.name] for f in files[2:])
    with np.load(files[3]) as obj:
        x, v = obj["x64"], obj["v64"]
    with np.load(path) as obj:
        lane = obj["lane"]
        assert np.array_equal(x.astype("f4"), obj["x"])
        assert np.array_equal(v.astype("f4"), obj["v"])
        drac_full = obj["drac"]
    with np.load(files[2]) as obj:
        detail = dict(obj)
    f, i, drac, lead, tt, same_tt, bad = [detail[k] for k in (
        "frames","cars","drac","risk_leader","ttc","ttc_same","bad")]
    exact = zone_mask(x, x[ANCHOR,0], PERIOD)
    exact[:ANCHOR+1] = False
    exact[:,0] = False
    f0,i0 = np.nonzero(exact)
    assert np.array_equal(f,f0) and np.array_equal(i,i0)
    assert np.array_equal(drac_full[f,i], drac.astype("f4"))
    gap = (x[f,lead]-x[f,i]) % PERIOD - 5.
    closing = v[f,i]-v[f,lead]
    valid = (gap > 0) & (closing > 0)
    assert np.all(lead >= 0)
    same(np.divide(closing**2, 2*gap, out=np.zeros(len(f)), where=valid), drac)
    same(np.divide(gap, closing, out=np.full(len(f),np.inf), where=valid), same_tt)
    weight = edi_excess(drac)*DT
    exposed = float(len(f)*DT)
    high = drac > DRAC_TH
    edi = float(weight.sum())
    row = inputs["metrics"].loc[(arm,seed)]
    high_time = float(high.sum()*DT)
    risk = dict(edi=edi, exposure=exposed, edi_rate=edi/exposed, high_time=high_time,
                high_share=high_time/exposed, excess_mean=edi/high_time if high_time else 0.,
                uncapped=float(np.maximum(drac-DRAC_TH,0.).sum()*DT),
                saturation_time=float((drac>=DRAC_TH+DRAC_CAP).sum()*DT),
                valid_gap_edi=float(weight[~bad].sum()), valid_gap_exposure=float((~bad).sum()*DT),
                **time_risk(tt,same_tt,exposed))
    # TET/TIT are rebuilt independently from the stored event-level TTC.
    for key, value in risk.items():
        same(value, row[key])
    book,dose,events,actions = check_actions(arm,seed,inputs["actions"].loc[(arm,seed)],
        inputs["people"].loc[(arm,seed)], inputs["states"].loc[(arm,seed)],
        detail,(x,v,lane),path,receipt)
    # Bins are fixed before comparing outcomes. Segment membership uses each arm's positions.
    tbin = np.searchsorted(TIMES[1:], f*DT, side="right")
    dbin = np.searchsorted(DISTANCES[1:], signed_distance(x[ANCHOR,0],x[f,i]), side="left")
    assert np.all(dbin < 3) and np.all(tbin < 6)
    vec = pd.DataFrame(dict(frame=f,vid=i,lead=lead,tbin=tbin,dbin=dbin,lane=lane[f,i],
        edi=weight,high=high.astype(int)*DT,exposure=DT,tt=tt,drac=drac,gap=gap,closing=closing))
    space = vec.groupby(["tbin","dbin","lane"],as_index=False)[["edi","high","exposure"]].sum()
    same(space.edi.sum(), eri := risk["edi"])
    pairs = vec.loc[high].groupby(["vid","lead"],as_index=False).agg(
        edi=("edi","sum"),high=("high","sum"),onset=("frame","min"),peak=("drac","max"),
        gap=("gap","mean"),closing=("closing","mean"))
    same(pairs.edi.sum(),eri)
    # The same vehicle-frame key allows a closed difference even as vehicles enter and leave.
    ledger = np.zeros_like(exact,dtype=np.float64)
    ledger[f,i] = weight
    phases = np.bincount(tbin,weights=weight,minlength=6)
    return dict(risk=risk,book=book,space=space,pairs=pairs,dose=dose,actions=actions,
                events=events,phase=phases,ledger=ledger,zone=exact,
                rx_x=x[:ANCHOR+1].copy(),rx_v=v[:ANCHOR+1].copy(),
                rx_lane=lane[:ANCHOR+1].copy(), receipt=receipt,hashes=hashes,
                last_start=max((e["t_start"] for e in actions["completed_or_started"]),default=None))


def compare(seed,left,right,arms):
    label = "-".join(arms)
    lp,rp = left["book"],right["book"]
    assert lp.index.equals(rp.index)
    same(lp.t,rp.t)
    same(lp.sort_index().initial,rp.sort_index().initial)
    same(lp.sort_index().target,rp.sort_index().target)
    for k in ("rx_x","rx_v","rx_lane"):
        assert np.array_equal(left[k],right[k])
    assert left["receipt"]["native_draws_hash"] == right["receipt"]["native_draws_hash"]
    assert left["receipt"]["cfg"] == right["receipt"]["cfg"]
    dual = lp.join(rp,lsuffix="_eta",rsuffix="_open")
    dual["started_class"] = np.select(
        [dual.started_eta & dual.started_open,dual.started_eta,dual.started_open],
        ["both","eta_only","open_only"],default="neither")
    dual["delta_start_s"] = dual.start_s_eta-dual.start_s_open
    dual["delta_dist_m"] = signed_distance(dual.dist_eta,dual.dist_open)
    dual["delta_wait_s"] = dual.wait_s_eta-dual.wait_s_open
    dual["delta_impulse"] = dual.impulse_eta-dual.impulse_open
    lv,rv=left["risk"],right["risk"]
    one=dict(seed=seed, pair=label, contact_eta=left["receipt"]["contact"],
        contact_open=right["receipt"]["contact"])
    for k,val in lv.items():
        one[k+"_eta"],one[k+"_open"],one[k+"_diff"] = val,rv[k],val-rv[k]
    fac=("exposure","high_share","excess_mean")
    for name,effect in zip(fac,product_decomposition(np.array([lv[k] for k in fac]),
                                                      np.array([rv[k] for k in fac]))):
        one[name+"_component"] = effect
    one.update(rx=len(dual), issued_eta=int(lp.issued.sum()), issued_open=int(rp.issued.sum()),
        starts_eta=int(lp.started.sum()),starts_open=int(rp.started.sum()),
        zone_eta=int(lp.in_zone.sum()),zone_open=int(rp.in_zone.sum()),
        natural_eta=len(left["events"])-int(lp.started.sum()),natural_open=len(right["events"])-int(rp.started.sum()),
        dose_eta=float(left["dose"].sum()),dose_open=float(right["dose"].sum()))
    for part in ("both","eta_only","open_only","neither"):
        one[part]=int(dual.started_class.eq(part).sum())
    dif = left["ledger"]-right["ledger"]
    share = left["zone"] & right["zone"]
    one["both_in_zone_edi_diff"]=float(dif[share].sum())
    one["only_eta_in_zone_edi_diff"]=float(dif[left["zone"]&~share].sum())
    one["only_open_in_zone_edi_diff"]=float(dif[right["zone"]&~share].sum())
    same(sum(one[s] for s in ("both_in_zone_edi_diff","only_eta_in_zone_edi_diff",
        "only_open_in_zone_edi_diff")),one["edi_diff"])
    by_car = dif.sum(axis=0)
    for part,g in dual.groupby("started_class"):
        one[part+"_edi_diff"]=float(by_car[g.index].sum())
    one["nonreceiver_edi_diff"]=float(np.delete(by_car,dual.index).sum())
    same(sum(one.get(s+"_edi_diff",0.) for s in ("both","eta_only","open_only","neither",
        "nonreceiver")),one["edi_diff"])
    phase=[]
    for j,(a,b) in enumerate(zip(TIMES[:-1],TIMES[1:])):
        tv=(np.arange(len(left["dose"]))*DT>=a)&(np.arange(len(left["dose"]))*DT<b)
        phase.append(dict(seed=seed,pair=label,start=a,end=min(b,320.),edi_eta=left["phase"][j],
            edi_open=right["phase"][j],edi_diff=left["phase"][j]-right["phase"][j],
            dose_eta=left["dose"][tv].sum(),dose_open=right["dose"][tv].sum(),
            dose_diff=(left["dose"][tv]-right["dose"][tv]).sum()))
    first={}
    for name,x in [("edi",dif),("dose",left["dose"]-right["dose"])]:
        indices=np.flatnonzero(np.any(np.abs(x)>1.e-10,axis=1) if x.ndim>1 else np.abs(x)>1.e-10)
        first["first_"+name+"_diff_s"]=float(indices[0]*DT) if len(indices) else None
    one.update(first)
    by_pair=left["pairs"].merge(right["pairs"],on=["vid","lead"],how="outer",suffixes=("_eta","_open"),
        validate="one_to_one")
    by_pair["edi_diff"]=by_pair.edi_eta.fillna(0.)-by_pair.edi_open.fillna(0.)
    same(by_pair.edi_diff.sum(),one["edi_diff"])
    space=left["space"].merge(right["space"],how="outer",on=["tbin","dbin","lane"],
        suffixes=("_eta","_open"),validate="one_to_one")
    for k in ("edi","high","exposure"):
        space[k+"_diff"]=space[k+"_eta"].fillna(0.)-space[k+"_open"].fillna(0.)
        same(space[k+"_diff"].sum(),one[("high_time" if k=="high" else k)+"_diff"])
    return one,dual.reset_index().assign(seed=seed,pair=label),phase,by_pair.assign(seed=seed,pair=label),space.assign(seed=seed,pair=label)


def summaries(summary, phases, space):
    rng=np.random.default_rng(8009)
    metrics = [c for c in summary if c.endswith(("_diff","_component")) and "first" not in c]
    for key in ("issued","starts","zone","natural","dose"):
        summary[key+"_diff"]=summary[key+"_eta"]-summary[key+"_open"]
        metrics.append(key+"_diff")
    new=[]
    for label, group in summary.groupby("pair"):
        for sample,q in [("all",group),("no_contact",group[(group.contact_eta==0)&(group.contact_open==0)])]:
            if q.empty: continue
            indices=rng.integers(0,len(q),size=(20000,len(q)))
            for key in metrics:
                z=q[key].fillna(0.).to_numpy()
                lo,hi=np.quantile(z[indices].mean(axis=1),[.025,.975])
                new.append(dict(pair=label,sample=sample,metric=key,n=len(z),mean=z.mean(),
                    median=np.median(z),lo=lo,hi=hi,up=int((z>1.e-9).sum()),down=int((z<-1.e-9).sum())))
    for sample,q in [("all",summary),("no_contact",summary[(summary.contact_eta==0)&(summary.contact_open==0)])]:
        cross=q.pivot(index="seed",columns="pair",values="edi_diff").dropna()
        if cross.shape[1]!=2 or cross.empty: continue
        z=(cross["B1L2-B1L3"]-cross["L2-L3"]).to_numpy()
        lo,hi=np.quantile(z[rng.integers(0,len(z),size=(20000,len(z)))].mean(axis=1),[.025,.975])
        new.append(dict(pair="ETA_diff_with_B1_minus_without",sample=sample,metric="edi_diff",n=len(z),
            mean=z.mean(),median=np.median(z),lo=lo,hi=hi,up=int((z>1.e-9).sum()),down=int((z<-1.e-9).sum())))
    p=phases.groupby(["pair","start","end"],as_index=False)[["edi_diff","dose_diff"]].mean()
    spatial=space.groupby(["pair","tbin","dbin","lane"],as_index=False)[["edi_diff","high_diff","exposure_diff"]].sum()
    spatial[["edi_diff","high_diff","exposure_diff"]]/=summary.groupby("pair").size().max()
    return pd.DataFrame(new),p,spatial


def main(stage):
    OUT.mkdir(exist_ok=True,parents=True)
    source = hashfile(ACCEPTED/"final_checks.json")
    script = hashfile(Path(__file__))
    pilot=stage=="pilot"
    if not pilot:
        gate=read(OUT/"pilot.json")
        assert gate["passed"] and gate["script"]==script and gate["source"]==source
        assert all(hashfile(OUT/name)==value for name,value in gate["saved"].items())
    tables=source_tables()
    individual, people, phases, pairs, space = [], [], [], [], []
    inputs = {}
    for seed in [240] if pilot else SEEDS:
        data={a:load_arm(a,seed,tables) for a in ARMS}
        for a,b in PAIRS:
            row,h,f,k,s=compare(seed,data[a],data[b],(a,b))
            individual.append(row)
            people.append(h)
            phases.extend(f)
            pairs.append(k)
            space.append(s)
        for signed in data.values():inputs.update(signed["hashes"])
        print(stage, seed, [(r["pair"],round(r["edi_diff"],4)) for r in individual[-2:]],flush=True)
    main_table=pd.DataFrame(individual)
    phase_table=pd.DataFrame(phases)
    space_table=pd.concat(space,ignore_index=True)
    stats,phase_mean,space_mean=summaries(main_table,phase_table,space_table)
    artifacts=dict(run_pairs=main_table,actions=pd.concat(people,ignore_index=True),phases=phase_table,
        risky_pairs=pd.concat(pairs,ignore_index=True),space=space_table,summary=stats,
        phase_mean=phase_mean,space_mean=space_mean)
    saved={}
    for name,df in artifacts.items():
        output=OUT/f"{stage}_{name}.csv"
        df.to_csv(output,index=False)
        saved[output.name]=hashfile(output)
    file_write(OUT/f"{stage}.json",dict(passed=True,stage=stage,script=script,source=source,
        inputs=inputs,saved=saved,runs=len(individual)*2,
        thresholds=dict(edi_tolerance=TOL,times=TIMES.tolist(),distances=DISTANCES.tolist())))


if __name__=="__main__":
    cli=argparse.ArgumentParser()
    cli.add_argument("stage",choices=["pilot","offline"])
    main(cli.parse_args().stage)
