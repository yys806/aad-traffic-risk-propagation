"""Expand only verified replay contrasts and reuse identical planned interventions."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from eta_attribution_009 import OUT, SEEDS
from run_controller_007 import file_write, hashfile, read
from run_eta_009 import ARMS, DESIGN, MICRO, check_run, gate, saved, version
from replay_empty_009 import run_allow_empty


def manifest():
    """Canonicalize single-action replays by seed, vehicle and clock."""
    design=read(DESIGN)
    result={}
    for seed in SEEDS:
        cache={}
        plan=design["planned"][str(seed)]["micro"]
        for arm in ARMS:
            key=(arm,seed)
            if arm in MICRO:
                if arm not in plan:continue
                identity=(plan[arm]["vid"],plan[arm]["time"])
                key=cache.setdefault(identity,key)
            result[arm,seed]=key
    return result


def records():
    r=read(OUT/"replay_batch.json")
    assert r["passed"] and r["version"]==version()
    assert r["batch_script"]==hashfile(Path(__file__))
    assert r["empty_script"]==hashfile(Path(__file__).with_name("replay_empty_009.py"))
    assert {(e["arm"],e["seed"]) for e in r["rows"]}==manifest().keys()
    for e in r["rows"]:
        assert saved(e.get("reused_from",e["arm"]),e["seed"]) is not None
    return r


def main(workers):
    for stage in ("reference","replay_pilot","replay_contact"):
        gate(stage)
    planned=manifest()
    unique=tuple(dict.fromkeys(planned.values()))
    missing=[job for job in unique if saved(*job) is None]
    print("formal",len(planned),"roles",len(unique),"unique",len(missing),"new",flush=True)
    if missing:
        with ProcessPoolExecutor(max_workers=min(len(missing),workers),max_tasks_per_child=1) as pool:
            list(pool.map(run_allow_empty,missing))
    checked={}
    for job in unique:
        checked[job]=check_run(*job)
    rows=[]
    for (arm,seed),job in planned.items():
        row=checked[job].copy()
        if not row["started"]:row["median_start"]=None
        if arm!=job[0]:
            row.update(arm=arm,reused_from=job[0])
        rows.append(row)
    file_write(OUT/"replay_batch.json",dict(passed=True,stage="replay_batch",rows=rows,version=version(),
        batch_script=hashfile(Path(__file__)),empty_script=hashfile(Path(__file__).with_name("replay_empty_009.py")),
        unique=len(unique),roles=len(rows),new=len(missing)))
    records()


if __name__=="__main__":
    cli=argparse.ArgumentParser()
    cli.add_argument("--workers",type=int,default=8)
    main(cli.parse_args().workers)
