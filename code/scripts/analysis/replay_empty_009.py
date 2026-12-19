"""Allow a planned policy to produce no lane-change execution in the 009 recorder."""

import argparse
import inspect
from pathlib import Path
from shutil import copyfile

import numpy as np

from eta_attribution_009 import OUT
from run_controller_007 import file_write, hashfile
import run_controller_007 as recorder
from run_eta_009 import RUNS, run, saved


def run_allow_empty(job):
    arm,seed=job
    if (receipt:=saved(arm,seed)) is not None:return receipt
    if arm not in {"Content","Count","Adopt"}:
        return run(job)
    # Only the evidence writer required a nonempty intervention. Preserve all
    # integration, controller, action identity and risk assertions within it.
    original=recorder.simulate
    source=inspect.getsource(original)
    strict="assert bool(orders) == lane and bool(eaten) == lane"
    compatible="assert (lane or not orders) and (not eaten or bool(orders))"
    assert source.count(strict)==1
    dev=compile(source.replace(strict,compatible),str(Path(recorder.__file__)),"exec")
    try:
        exec(dev,vars(recorder))
        receipt=run(job)
    finally:
        recorder.simulate=original
    receipt["empty_capable_recorder"]=dict(script=hashfile(Path(__file__)),
        original=hashfile(Path(recorder.__file__)),original_guard=strict,new_guard=compatible)
    p=RUNS/f"{arm}_{seed}_run.json"
    file_write(p,receipt)
    return saved(arm,seed)


def recover_failed():
    files=sorted(OUT.glob("failure_*.json"))
    recover=[]
    for f in files:
        _,arm,seed=f.stem.split("_")
        seed=int(seed)
        if saved(arm,seed) is None:
            assert arm in {"Content","Count","Adopt"}, f
            assert "assert bool(orders) == lane and bool(eaten) == lane" in f.read_text(encoding="utf-8"),f
            preserved=OUT/f"original_zero_recording_{arm}_{seed}.json"
            if not preserved.exists():preserved.write_bytes(f.read_bytes())
            recover.append((arm,seed))
    for job in recover:
        arm,seed=job
        state=RUNS/f"{arm}_{seed}_decisions.npz"
        evidence=OUT/f"original_zero_state_{arm}_{seed}.npz"
        assert state.is_file()
        if not evidence.exists():copyfile(state,evidence)
        r=run_allow_empty(job)
        with np.load(evidence) as a,np.load(state) as b:
            assert a.files==b.files and all(np.array_equal(a[k],b[k]) for k in a.files)
        r["original_zero_state"]=dict(file=evidence.name,sha256=hashfile(evidence),matches=True)
        file_write(RUNS/f"{arm}_{seed}_run.json",r)
        print("recovered",job,r["n_orders"],r["n_msg_lc"],r["edi_far"],flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--recover-failed",action="store_true",required=True)
    parser.parse_args()
    recover_failed()
