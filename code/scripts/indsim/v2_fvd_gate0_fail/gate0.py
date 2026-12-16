"""Run the nine prescribed A0 Gate-0 cases once and evaluate all five gates."""

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
from statistics import median

from engine import COOLDOWN_STEPS, DECISION_STEPS, GAP_GAIN, SPEED_GAIN, TRANSITION_STEPS, TTC_MIN, run
from scenario import (CAR_LENGTH, DT, EVENT_SPEED, FVD, HOLD, OBS, RAMP, RING,
                      SIDE_HW, VEHICLES, WARM, lane_counts)


@dataclass(frozen=True)
class Case:
    """One row of the fixed matrix."""

    group: str
    hw: float
    seed: int
    delta_v_th: float = 8.0
    src: bool = True


CASES = (
    *(Case("dense", 45.0, seed) for seed in (380, 381, 382)),
    *(Case("sparse", 57.5, seed) for seed in (380, 381, 382)),
    Case("no_source", 45.0, 380, src=False),
    Case("calibration", 45.0, 380, delta_v_th=0.0),
    Case("calibration", 45.0, 380, delta_v_th=30.0),
)


def stability(model):
    """Check the requested linear FVD condition at actual equilibrium gaps."""
    limit = model.kappa / 2 + model.velocity_gain
    rows = []
    for hw in (45.0, 57.5):
        counts = lane_counts(hw)
        gaps = [RING / count - CAR_LENGTH for count in counts]
        slopes = [float(model.slope(gap)) for gap in gaps]
        rows.append({
            "hw": hw, "lane_counts": counts, "net_gaps": gaps, "slopes_per_s": slopes,
            "limit_per_s": limit, "passed": max(slopes) < limit,
        })
    return rows


def adjudicate(rows):
    """Evaluate all gates, including the paired three-point lane-change sweep."""
    dense = [row for row in rows if row["group"] == "dense"]
    sparse = [row for row in rows if row["group"] == "sparse"]
    control = next(row for row in rows if row["group"] == "no_source")
    dense_median = median(row["edi_far"] for row in dense)
    sparse_median = median(row["edi_far"] for row in sparse)
    source_frames = sum(row["source_lane_frames"] for row in dense)
    exceedances = sum(row["source_lane_exceedances"] for row in dense)
    pooled_frac = exceedances / source_frames if source_frames else None
    calibration = {row["delta_v_th"]: row["lane_changes_per_veh"] for row in rows
                   if row["src"] and row["hw"] == 45 and row["seed"] == 380}
    high, mid, low = (calibration[threshold] for threshold in (0.0, 8.0, 30.0))
    return {
        "checks": {
            "G0-1": all(row["contact"] == 0 and row["min_gap"] > 0 for row in rows),
            "G0-2a": dense_median > 1 and pooled_frac is not None and 0.005 <= pooled_frac <= 0.03,
            "G0-2b": sparse_median > 1,
            "G0-3": low <= 0.05 < mid < 1.0 <= high,
            "G0-4": control["edi_far"] < 0.1,
        },
        "dense_median_edi": dense_median,
        "dense_frac_over_34": pooled_frac,
        "sparse_median_edi": sparse_median,
        "calibration": calibration,
        "no_source_edi": control["edi_far"],
    }


def main():
    """Emit each real run and return a nonzero status for a failed Gate-0."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="also save the full report as new JSON")
    args = parser.parse_args()
    if args.output is not None and args.output.exists():
        parser.error(f"report already exists: {args.output}")

    model = FVD()
    parameters = {
        **asdict(model), "car_length": CAR_LENGTH, "ring": RING, "vehicles": VEHICLES,
        "side_hw_nominal": SIDE_HW, "dt": DT, "warm": WARM, "obs": OBS,
        "event_speed": EVENT_SPEED, "event_ramp": RAMP, "event_hold": HOLD,
        "ttc_min": TTC_MIN, "speed_gain": SPEED_GAIN, "gap_gain": GAP_GAIN,
        "decision_period": DECISION_STEPS * DT, "transition": TRANSITION_STEPS * DT,
        "cooldown": COOLDOWN_STEPS * DT,
    }
    string_stability = stability(model)
    print(json.dumps({"parameters": parameters, "stability": string_stability}), flush=True)
    rows = []
    for case in CASES:
        row = {**asdict(case), **run(case.hw, case.seed, case.delta_v_th, case.src, model)}
        print(json.dumps(row, allow_nan=False), flush=True)
        rows.append(row)
    summary = adjudicate(rows)
    exit_code = int(not all(summary["checks"].values()))
    summary["exit_code"] = exit_code
    print(json.dumps(summary, allow_nan=False), flush=True)

    if args.output is not None:
        report = {"parameters": parameters, "stability": string_stability, "runs": rows, **summary}
        with args.output.open("x", encoding="utf-8") as out:
            json.dump(report, out, indent=2, allow_nan=False)
            out.write("\n")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
