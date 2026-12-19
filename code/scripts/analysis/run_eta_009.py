"""Isolated replay and matched controls for the Stage I ETA comparison."""

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import traceback

import numpy as np
import pandas as pd

from eta_attribution_009 import ACCEPTED, OUT, PERIOD, SEEDS, sidecar, signed_distance, same
from run_origin_008 import OriginQueue
import run_controller_007 as recorder
from run_controller_007 import DT, cached, file_write, hashfile, read

RUNS=OUT/"runs"
DESIGN=OUT/"replay_design.json"
REFERENCE={"RefL3":"L3","RefB1L2":"B1L2"}
LIVE={"Content":"L2","Adopt":"L2"}
MICRO=("Early","Late","Inside","Near")
ARMS=("Count",*MICRO,*LIVE)


def version():
    return recorder.hashes() | {p.name:hashfile(p) for p in
        (Path(__file__),DESIGN,Path(__file__).with_name("run_origin_008.py"))}


class AdmittedMessages(dict):
    def __init__(self,allowed):
        super().__init__()
        self.allowed=set(allowed)

    def __setitem__(self,vid,message):
        if vid in self.allowed:super().__setitem__(vid,message)


class ReplayQueue(OriginQueue):
    def __init__(self,exact_frame=None):
        super().__init__()
        self.exact_frame=exact_frame

    def keys(self):
        available=super().keys()
        if self.exact_frame is None:return available
        return available if self.k+1==self.exact_frame else []


def load_job(arm,seed,design):
    plan=design["planned"][str(seed)]
    source=REFERENCE.get(arm,LIVE.get(arm,"L3"))
    donor=plan["donors"][source]
    base=read(Path(donor["actions"]))
    receipt=read(Path(donor["receipt"]))
    schedule=defaultdict(list)
    cancelling=defaultdict(list)
    start=None
    if arm in REFERENCE or arm=="Count":
        selected=set(plan["quantity"]) if arm=="Count" else set(plan["receivers"])
        for r in base["requests"]:
            if r["vid"] in selected:schedule[round(r["t"]/DT)-1].append(r)
    if arm in REFERENCE:
        for r in receipt["cancelled"]:
            cancelling[r["frame"]].append(r["vid"])
    if arm in MICRO:
        e=plan["micro"][arm]
        start=round(e["time"]/DT)
        # Order at a kernel hook one step before its stamped time.
        k=start-round(1./DT)-1
        assert k>=400 and e["vid"] in plan["receivers"]
        schedule[k].append(dict(vid=e["vid"],t=(k+1)*DT,kind="lc"))
    return plan,donor,base,receipt,schedule,cancelling,start


def saved(arm,seed):
    p=RUNS/f"{arm}_{seed}_run.json"
    if not p.exists():return None
    r=read(p)
    assert r["replay_version"]==version() and r["hashes"]==recorder.hashes(),p
    assert r["saved"]=={name:hashfile(RUNS/name) for name in r["saved"]},p
    return r


def simulate(arm,seed):
    import hdm_core_v3 as core
    import mobil
    import run_076_periodic as bind

    design=read(DESIGN)
    plan,donor,old,prior,schedule,cancelling,start=load_job(arm,seed,design)
    q=ReplayQueue(start)
    engine,bind_call,observer=core.run,bind.run_one,bind.ControllerHook
    original_save=recorder.file_write
    prior_runs=recorder.RUNS
    brake=arm=="RefB1L2"
    issued=[]
    cancelled=[]
    skipped=[]
    live=arm in LIVE
    n=0

    class ReplayHook(observer):
        def __init__(self,*args,**kwargs):
            super().__init__(*args,**kwargs)
            if arm=="Adopt":self.v2_msg=AdmittedMessages(plan["adopt"])

        def __call__(self,**state):
            nonlocal n
            k,t,x,v,lane=[state[key] for key in ("k","t","x","v","lane")]
            q.enter(k,lane,self.lc_out)
            before=set(self.lc_out)
            if live:
                acc=super().__call__(**state)
                cancelled.extend(dict(vid=int(i),time=t,frame=k,reason="gain_or_eta") for i in before-set(self.lc_out))
            else:
                # Keep native longitudinal control. The external tape owns lane requests.
                original=self.no_lc_permit
                v2=self.v2_control
                self.no_lc_permit=True
                if arm!="Count" and k>400:self.v2_control=False
                try:
                    acc=super().__call__(**state)
                finally:
                    self.no_lc_permit=original
                    self.v2_control=v2
                cancelled.extend(dict(vid=int(i),time=t,frame=k,reason="gain") for i in before-set(self.lc_out))
                for i in cancelling[k]:
                    assert i in self.lc_out
                    del self.lc_out[i]
                    cancelled.append(dict(vid=i,time=t,frame=k,reason="tape"))
                for row in schedule.get(k,()):
                    i=row["vid"]
                    n+=1
                    assert abs(t-row["t"])<1.e-9
                    if lane[i]!=0 or i not in self.v2_msg:
                        skipped.append(dict(vid=i,frame=k,reason="left_source_lane_or_unavailable"))
                        continue
                    if arm=="Count":
                        g=mobil.incentive_only(i,x,v,state["lane_index"],0,1,p=self.v2_bias_p,v0=self.v2_bias_v0)
                        if g+self.v2_mobil_bias<self.v2_bias_a_th:
                            skipped.append(dict(vid=i,frame=k,reason="gain",gain=float(g)))
                            continue
                    m=self.v2_msg[i]
                    d=(m["x_src"]+self.w_tail*max(0.,t-m["t_evt"])-x[i])%self.period
                    eta=d/max(v[i]-self.w_tail,.001)
                    if arm in REFERENCE:same((d,eta),(row["D"],row["eta"]),1.e-10)
                    self.v2_log.append(dict(t=t,vid=i,kind="lc",D=float(d),eta=float(eta)))
                    assert i not in self.lc_out
                    self.lc_out[i]=t+self.tau_react
                    if arm in MICRO:
                        # Use the native execution boundary even under floating-point roundoff.
                        self.lc_out[i]=min(self.lc_out[i],start*DT)
                    issued.append(i)
            q.register()
            return acc

    def kernel(**kw):
        assert not kw["lc_auto"] and not kw["lc_trigger"]
        q.src=kw["lc_trigger"]
        return engine(**(kw | dict(lc_trigger=q)))

    def bind_wrapper(*args,**kw):
        bind.ControllerHook=ReplayHook
        kw["hook_kw"].update(v2_mobil_bias=3.,v2_bias_require_eta=live or arm=="RefB1L2")
        if arm=="Content":kw["msg_x_offset"]=design["payload_offset"]
        try:
            out,z=bind_call(*args,**kw)
        finally:
            bind.ControllerHook=observer
        assert n==sum(len(rows) for rows in schedule.values())
        assert q.k==6399 and not q.pending
        recorder.npz(RUNS/f"{arm}_{seed}_decisions.npz",x64=z["hist_x"],v64=z["hist_v"],acc=z["hist_a"])
        return out,z

    def publish(path,row):
        if path.name==f"{arm}_{seed}_run.json":
            event=read(RUNS/f"{arm}_{seed}_actions.json")
            done={(e["veh_id"],round(e["t_start"]/DT)) for e in event["completed_or_started"]}
            assert set(q.removed)==done
            assert not skipped if arm in REFERENCE else True
            d=RUNS/f"{arm}_{seed}_decisions.npz"
            row["saved"][d.name]=hashfile(d)
            row.update(replay_version=version(),donor=donor,requested_slots=n,
                scheduled_issued=issued,skipped=skipped,cancelled=cancelled,origin_expired=q.expired,
                origin_lane=q.bound,micro=plan["micro"].get(arm),admitted=plan["adopt"] if arm=="Adopt" else plan["receivers"])
        original_save(path,row)

    recorder.RUNS=RUNS
    recorder.OFFSETS[arm]=(brake,True)
    bind.run_one=bind_wrapper
    core.run=kernel
    recorder.file_write=publish
    try:
        recorder.simulate(arm,seed)
    finally:
        recorder.RUNS=prior_runs
        bind.run_one=bind_call
        core.run=engine
        recorder.file_write=original_save
    return saved(arm,seed)


def run(job):
    arm,seed=job
    if (old:=saved(arm,seed)) is not None:return old
    try:
        return simulate(arm,seed)
    except Exception:
        file_write(OUT/f"failure_{arm}_{seed}.json",dict(error=traceback.format_exc(),version=version()))
        raise


def check_run(arm,seed):
    """Verify matched delivery and exact reference reproduction before expansion."""
    import contact_strategy_008 as contact

    design=read(DESIGN)
    p,donor,old,ref,_,_,k=load_job(arm,seed,design)
    tag=f"{arm}_{seed}"
    row=saved(arm,seed)
    assert row is not None
    rec=read(RUNS/f"{tag}_actions.json")
    assert rec["received"]==old["received"]
    assert row["native_draws_hash"]==ref["native_draws_hash"] and row["cfg"]==ref["cfg"]
    orders={o["vid"]:o for o in rec["requests"]}
    actions=rec["completed_or_started"]
    started={o["veh_id"] for o in actions}
    cancel={o["vid"] for o in row["cancelled"]}
    expiry={o["vid"] for o in row["origin_expired"]}
    pending=set(row["lc_pending"])
    assert set(orders)==set.union(started,cancel,expiry,pending)
    assert len(orders)==sum(map(len,(started,cancel,expiry,pending)))
    assert all((e["from_lane"],e["to_lane"])==(0,1) for e in actions)
    assert all(q==0 for q in row["origin_lane"].values())
    d1=Path(donor["path"])
    d2=RUNS/f"{tag}.npz"
    with np.load(d1) as a,np.load(d2) as b:
        for name in ("x","v","lane"):
            stop=None if arm in REFERENCE else 401
            assert np.array_equal(a[name][:stop],b[name][:stop]),(arm,seed,name)
    if arm in REFERENCE:
        assert rec==old,(arm,seed)
        assert row["origin_expired"]==ref.get("origin_expired",[])
        assert row["contact"]==ref["contact"] and row["n_lc_events"]==ref["n_lc_events"]
        assert hashfile(sidecar(d2,"_events.json"))==hashfile(sidecar(d1,"_events.json"))
        with np.load(sidecar(d1,"_detail.npz")) as a,np.load(sidecar(d2,"_detail.npz")) as b:
            assert a.files==b.files
            assert all(np.array_equal(a[key],b[key]) for key in a.files)
        with np.load(sidecar(d1,"_decisions.npz")) as a,np.load(sidecar(d2,"_decisions.npz")) as b:
            assert all(np.array_equal(a[key],b[key]) for key in ("x64","v64","acc"))
    if arm=="Count":
        selected=set(p["quantity"])
        assert set(orders)<=selected and len(orders)+len(row["skipped"])==len(selected)
        original={o["vid"]:o["t"] for o in old["requests"]}
        assert all(o["t"]==original[i] for i,o in orders.items())
    if arm=="Adopt":assert set(orders)<=set(p["adopt"])<set(p["receivers"])
    if arm in LIVE:assert all(o["eta"]<=20 for o in orders.values())
    with np.load(sidecar(d2,"_decisions.npz")) as data:
        x,v=data["x64"],data["v64"]
        if arm in MICRO:
            with np.load(cached(seed)) as base:
                assert np.array_equal(x[:k+1].astype("f4"),base["x"][:k+1])
                assert np.array_equal(v[:k+1].astype("f4"),base["v"][:k+1])
            assert len(actions)==len(orders)==1
            ev=actions[0]
            spec=p["micro"][arm]
            assert ev["veh_id"]==spec["vid"] and ev["t_start"]==spec["time"]
            same(signed_distance(x[400,0],ev["x_start"]),spec["dist"],.003)
    if row["contact"] or seed==257:
        contact.RUNS=RUNS
        hits=contact.contacts(tag)
        assert len(hits)==row["contact"]
        if arm=="RefB1L2":
            known=pd.read_csv(ACCEPTED/"contact_pairs.csv").query("arm=='B1L2' and seed==257")
            assert {(h["frame"],h["car1"],h["car2"]) for h in hits}==set(
                known[["frame","car1","car2"]].itertuples(index=False,name=None))
        file_write(RUNS/f"{tag}_contacts.json",hits)
    with np.load(sidecar(d2,"_decisions.npz")) as data:
        anchor=float(data["x64"][400,0])
    locations=np.array([signed_distance(anchor,e["x_start"]) for e in actions])
    return dict(arm=arm,seed=seed,edi=row["edi_far"],contact=row["contact"],
        n_rx=row["n_rx"],n_admitted=len(row["admitted"]),slots=row["requested_slots"],
        n_orders=len(orders),started=len(started),zone=int(np.sum((locations>400)&(locations<=1500))),
        cancelled=len(cancel),expired=len(expiry),pending=len(pending),median_start=float(np.median([e["t_start"] for e in actions])),
        starts=[dict(vid=e["veh_id"],time=e["t_start"],dist=float(loc)) for e,loc in zip(actions,locations)])


def gate(name):
    record=read(OUT/f"{name}.json")
    assert record["passed"] and record["version"]==version()
    for item in record["rows"]:assert saved(item["arm"],item["seed"]) is not None
    return record


def main(stage,workers):
    RUNS.mkdir(exist_ok=True,parents=True)
    design=read(DESIGN)
    assert design["offline"]==hashfile(OUT/"offline.json") and read(OUT/"offline.json")["passed"]
    assert design["script"]==hashfile(Path(__file__).with_name("design_eta_009.py"))
    assert not recorder.subprocess.check_output(["git","diff","HEAD","--name-only","--","code/scripts/hdm"])

    def jobs_at(seed,arms):
        plan=design["planned"][str(seed)]["micro"]
        return [(a,seed) for a in arms if a not in MICRO or a in plan]

    if stage=="reference":
        jobs=[("RefL3",240)]
    elif stage=="replay_pilot":
        gate("reference")
        jobs=jobs_at(240,ARMS)
    elif stage=="replay_contact":
        gate("reference")
        gate("replay_pilot")
        jobs=[("RefB1L2",257)]+jobs_at(257,ARMS)
    else:
        gate("reference")
        gate("replay_pilot")
        gate("replay_contact")
        jobs=[job for seed in SEEDS for job in jobs_at(seed,ARMS)]
    missing=[job for job in jobs if saved(*job) is None]
    print(stage,len(jobs),"planned",len(missing),"new",flush=True)
    if missing:
        with ProcessPoolExecutor(max_workers=min(len(missing),workers),max_tasks_per_child=1) as pool:
            list(pool.map(run,missing))
    rows=[check_run(*job) for job in jobs]
    file_write(OUT/f"{stage}.json",dict(passed=True,stage=stage,rows=rows,version=version()))
    for row in rows:
        print(stage,row["arm"],row["seed"],row["n_orders"],row["started"],row["edi"],row["contact"],flush=True)


if __name__=="__main__":
    cli=argparse.ArgumentParser()
    cli.add_argument("stage",choices=["reference","replay_pilot","replay_contact","replay_batch"])
    cli.add_argument("--workers",type=int,default=6)
    args=cli.parse_args()
    main(args.stage,args.workers)
