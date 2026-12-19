"""Audit the paired ledger directly from immutable DRAC arrays and file hashes."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from edi_metrics import DRAC_CAP, DRAC_TH
from externality_012 import DT, K, LAST, N, PERIOD, ROOT, near, read, require, sha
from run_controller_007 import file_write


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=ROOT)
    p = ap.parse_args().root / "batch"
    r = read(p / "receipt.json")
    s = read(p / "summary/verification.json")
    require(r["passed"] and s["verified"] and s["input"] == sha(p / "receipt.json"), "batch provenance")
    for base, hashes in ((None, r["inputs"]), (p, r["outputs"]), (p / "summary", s["outputs"])):
        for name, digest in hashes.items():
            path = Path(name) if base is None else base / name
            require(sha(path) == digest, (name, "hash drift"))

    src = [Path(name) for name in r["inputs"] if Path(name).suffix == ".npz"
           and Path(name).stem.split("_")[0] in ("A0", "V2A1") and Path(name).stem.count("_") == 1
           and Path(name).stem.split("_")[1].isdigit() and Path(name).parent.name != "frames"]
    require(len(src) == 80, "native trajectory registry")
    cars = pd.read_parquet(p / "cars.parquet").set_index(["case", "seed", "veh"]).sort_index()
    ledger = pd.read_csv(p / "summary/paired_ledger.csv")
    ledger = ledger[ledger.scheme == "overall"].set_index(["case", "seed", "location"])
    worst = 0.
    max_tet_bound = {}
    cases = []
    for path in src:
        arm, seed = path.stem.split("_")
        case = "delay09" if path.parent.name == "delay09" else "main"
        cases.append((case, int(seed), arm))
        suffix = "a" if arm == "A0" else "v"
        with np.load(path, allow_pickle=False) as a:
            d = a["drac"][K+1:LAST+1, 1:].astype(float)
            x = a["x"]
        delta = np.remainder(float(x[K, 0]) - x[K+1:LAST+1, 1:].astype(float), PERIOD)
        in_zone = (delta > 400.) & (delta <= 1500.)
        initial = np.remainder(float(x[K, 0])-x[K, 1:].astype(float), PERIOD)
        vehicle = cars.loc[(case, int(seed))]
        require(np.array_equal(vehicle.index, np.arange(1, N)), path)
        require(np.array_equal((initial > 400.) & (initial <= 1500.), vehicle.cohort == "target_at_event"),
                (path, "fixed cohort"))
        # Integrate by frame from disjoint strata, independently of the vehicle-first ledger.
        for loc, keep in (("inside", in_zone), ("outside", ~in_zone), ("ring", slice(None))):
            sample = d[keep]
            high = sample[sample > DRAC_TH]-DRAC_TH
            via_archive = np.array([sample.size, np.minimum(high, DRAC_CAP).sum(), high.size,
                                    high.sum(), (sample >= DRAC_TH+DRAC_CAP).sum()])*DT
            vals = ledger.loc[(case, int(seed), loc), [f"{k}_{suffix}" for k in
                              ("exposure", "edi", "high", "uncapped", "saturated")]].to_numpy(float)
            near(via_archive, vals, 1e-7)
            worst = max(worst, float(np.max(abs(via_archive-vals))))

    require(len(set(cases)) == 80, "unique native trajectory registry")
    t = pd.read_csv(p / "topology.csv")
    require(int(t.near_zero_candidate_count.sum()) == 0, "net-gap sign precision")
    native = t[t.case == "delay09"]
    require(int(native.native_risk_leader_differences.sum()) == 0, "native risk leader validation")
    for q in (1, 1.5, 2):
        amb = f"ttc_ambiguous_{q:g}"
        nd = f"ttc_rebuilt_threshold_diff_{q:g}"
        require((native[nd]<=native[amb]).all(), (q, "threshold precision envelope"))
        max_tet_bound[str(q)] = dict(main_ambiguous_vehicle_frames=int(t[t.case == "main"][amb].sum()),
            main_max_abs_mean_paired_tet_error=float(t[t.case == "main"][amb].sum()*DT/20),
            native_threshold_reconstruction_disagreements=int(native[nd].sum()))

    file_write(p / "independent_checks.json", dict(passed=True, inputs_verified=len(r["inputs"]),
        output_hashes_verified=len(r["outputs"])+len(s["outputs"]), arms=len(cases),
        totals_checked=len(cases)*3*5, max_abs_aggregate_discrepancy=worst,
        ttc_threshold_precision=max_tet_bound, scalar_reference_frames=int(t.scalar_frames.sum()),
        source_receipt=sha(p / "receipt.json"), summary_receipt=sha(p / "summary/verification.json"),
        script=sha(Path(__file__))))
    print("Independent archive audit passed:", worst, max_tet_bound, flush=True)


if __name__ == "__main__":
    main()
