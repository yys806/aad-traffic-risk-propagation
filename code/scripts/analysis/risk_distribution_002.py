"""Audit and describe Stage I DRAC distributions and in-zone episodes."""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from pathlib import Path

import numpy as np

from edi_metrics import DRAC_CAP, DRAC_TH, DT, edi_excess, zone_mask
from paired_statistics import estimate

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hdm"))
from hdm_msg import count_episodes

ARMS = ("A0", "V2A1")
THRESHOLDS = (2.5, 3.0, 3.4, 4.0, 5.0, 9.0)
SATURATION = DRAC_TH + DRAC_CAP
QUANTILES = (0.5, 0.9, 0.95, 0.99, 0.995, 0.999, 1.0)
ROAD_M = 15000.0
EVENT_FIELDS = ("arm", "seed", "car", "first_frame", "last_frame", "n_high",
                "duration_s", "peak_drac", "edi", "left", "right")


def keyed_rows(paths):
    rows = {}
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            key = row["arm"], row["seed"]
            if key in rows:
                raise ValueError(f"Duplicate run {key}")
            rows[key] = row, path.parent / f"{key[0]}_{key[1]}.npz"
    return rows


def check_log(actual, reference):
    for field in ("run_arm", "edi_far", "lane_changes", "n_lc_events", "contact"):
        if actual.get(field) != reference[field]:
            raise ValueError(f"{actual['arm']} seed {actual['seed']} {field}: "
                             f"{actual.get(field)} != {reference[field]}")
    for field, expected in reference["cfg"].items():
        if actual.get("cfg", {}).get(field) != expected:
            raise ValueError(f"{actual['arm']} seed {actual['seed']} cfg.{field}: "
                             f"{actual.get('cfg', {}).get(field)} != {expected}")


def runs(mask):
    changes = np.flatnonzero(np.diff(mask, prepend=False, append=False))
    return changes.reshape(-1, 2)


def episodes(drac, in_zone, valid, high, first_frame, weights):
    events = []
    historical = []
    eligible = in_zone & valid
    for car in np.flatnonzero(high.any(axis=0)):
        def boundary(k):
            if k < 0 or k >= len(high):
                return "time"
            if not valid[k, car]:
                return "missing"
            return "region" if not in_zone[k, car] else "below"

        for lo, hi in runs(high[:, car]):
            events.append(dict(
                car=int(car + 1),
                first_frame=int(first_frame + lo),
                last_frame=int(first_frame + hi - 1),
                n_high=int(hi - lo),
                duration_s=float((hi - lo) * DT),
                peak_drac=float(drac[lo:hi, car].max()),
                edi=float(weights[lo:hi, car].sum() * DT),
                left=boundary(lo - 1),
                right=boundary(hi),
            ))
        for lo, hi in runs(eligible[:, car]):
            # Reuse historical short-gap merging and minimum active duration.
            # Encode the current strict threshold before merging so ties keep the same status.
            flags = high[lo:hi, car]
            active = np.flatnonzero(flags)
            if len(active) < 4:
                continue
            start = lo + active[0]
            stop = lo + active[-1] + 1
            for begin, end, duration in count_episodes(high[start:stop, car], DT, th=0.5):
                a, b = start + begin, start + end + 1
                historical.append(dict(
                    duration_s=duration, span_s=(b - a) * DT,
                    peak_drac=float(drac[a:b, car].max()),
                ))
    if sum(row["n_high"] for row in events) != int(high.sum()):
        raise ValueError("Episode active frames do not reconstruct threshold exposure")
    return events, historical


def q_summary(data, probabilities):
    if not len(data):
        return {str(q): None for q in probabilities}
    return {str(q): float(value) for q, value in zip(probabilities, np.quantile(data, probabilities))}


def per_run(actual, reference, path, analyse):
    check_log(actual, reference)
    cfg = actual["cfg"]
    anchor_frame = round(cfg["warm"] / DT)
    first = anchor_frame + 1
    expected = (round((cfg["warm"] + cfg["obs"]) / DT) + 1, cfg["n_veh"])
    with np.load(path, allow_pickle=False) as data:
        x, drac = data["x"], data["drac"]
        if x.shape != expected or drac.shape != expected or not np.isfinite(x[anchor_frame, 0]):
            raise ValueError(f"{path}: trajectories do not match the reference shape/anchor")
        if np.any(drac[anchor_frame] != 0):
            raise ValueError(f"{path}: nonzero DRAC on the unrecorded event frame")
        anchor = float(x[anchor_frame, 0])
        boundary_car_frames = int(zone_mask(x[anchor_frame, 1:], anchor, ROAD_M).sum())
        valid_x = np.isfinite(x[first:, 1:])
        in_zone = zone_mask(x[first:, 1:], anchor, ROAD_M)
        drac = drac[first:, 1:]
        valid = valid_x & np.isfinite(drac) & (drac >= 0)
        if not valid_x.all() or np.any(in_zone & ~valid):
            raise ValueError(f"{path}: missing position or invalid DRAC within the target region")
        values = drac[in_zone & valid]
        if not len(values):
            raise ValueError(f"{path}: no observed vehicle-time in the target region")
        weights = edi_excess(drac)
        edi = float(weights[in_zone & valid].sum() * DT)
        # Saved positions and DRAC are float32. The main log retains four decimals.
        if not math.isclose(edi, reference["edi_far"], rel_tol=0, abs_tol=0.001):
            raise ValueError(f"{path}: offline EDI {edi} != reference {reference['edi_far']}")
        result = dict(
            arm=actual["arm"], seed=actual["seed"], contact=actual["contact"],
            edi=edi, edi_reference=reference["edi_far"], trajectory=str(path),
            zone_frames=len(values), initial_zone_frames=boundary_car_frames,
            anchor_m=anchor, mean_drac=float(values.mean(dtype=np.float64)),
        )
        if not analyse:
            return result

        high = in_zone & valid & (drac > DRAC_TH)
        raw, historical = episodes(drac, in_zone, valid, high, first, weights)
        if not math.isclose(sum(event["edi"] for event in raw), edi, rel_tol=0, abs_tol=1e-6):
            raise ValueError(f"{path}: event EDI does not reconstruct region EDI")
        counts = {str(t): int(np.count_nonzero(values > t)) for t in THRESHOLDS}
        sat = values >= SATURATION
        result.update(
            thresholds=counts, saturated_frames=int(sat.sum()),
            saturated_edi=float(sat.sum() * DRAC_CAP * DT),
            quantiles=q_summary(values, QUANTILES),
            zero_drac_share=float(np.count_nonzero(values == 0) / len(values)),
            episodes=event_summary(raw, len(values)),
            historical=event_summary(historical, len(values), merged=True),
        )
        result["threshold_shares"] = {t: n / len(values) for t, n in counts.items()}
        result["sat_share"] = int(sat.sum()) / len(values)
        result["saturated_edi_share"] = result["saturated_edi"] / edi if edi else None
        for event in raw:
            event.update(arm=actual["arm"], seed=actual["seed"])
        return result, raw, historical, values


def event_summary(events, frames, *, merged=False):
    durations = [row["duration_s"] for row in events]
    summary = dict(
        n=len(events), rate=len(events) * 3600 / (frames * DT),
        active_s=math.fsum(durations),
        mean_s=float(np.mean(durations)) if durations else None,
        duration=q_summary(durations, (0.5, 0.9, 0.99, 1.0)),
        peak=q_summary([row["peak_drac"] for row in events], (0.5, 0.9, 0.99, 1.0)),
    )
    if merged:
        summary["span"] = q_summary([row["span_s"] for row in events], (0.5, 0.9, 0.99, 1.0))
        return summary
    complete = [row["duration_s"] for row in events
                if row["left"] == "below" and row["right"] == "below"]
    summary.update(
        truncated_time=sum("time" in (row.get("left"), row.get("right")) for row in events),
        truncated_region=sum("region" in (row.get("left"), row.get("right")) for row in events),
        truncated_missing=sum("missing" in (row.get("left"), row.get("right")) for row in events),
        complete_n=len(complete),
        complete_duration=q_summary(complete, (0.5, 0.9, 0.99, 1.0)),
    )
    return summary


def paired(rows, fn):
    index = {(row["arm"], row["seed"]): row for row in rows}
    seeds = sorted({row["seed"] for row in rows})
    pairs = []
    for seed in seeds:
        a, b = (index[arm, seed] for arm in ARMS)
        pairs.append(dict(seed=seed, a=fn(a), b=fn(b),
                          contact_a=a["contact"], contact_b=b["contact"]))
    result = estimate(pairs)
    clean = [p for p in pairs if p["a"] is not None and p["b"] is not None
             and not (p["contact_a"] or p["contact_b"])]
    result["n_up"] = sum(p["b"] > p["a"] for p in clean)
    result["n_tied"] = sum(p["b"] == p["a"] for p in clean)
    return result


def episode_time_difference(a, b):
    """Product decomposition of the difference in total active episode time."""
    if not a["n"] or not b["n"]:
        return None
    count_s = (b["n"] - a["n"]) * (a["mean_s"] + b["mean_s"]) / 2
    duration_s = (b["mean_s"] - a["mean_s"]) * (a["n"] + b["n"]) / 2
    total_s = b["active_s"] - a["active_s"]
    if not math.isclose(count_s + duration_s, total_s, rel_tol=0, abs_tol=1e-8):
        raise ValueError("Episode count and duration do not reconstruct the change in active time")
    return dict(count_component_s=count_s, duration_component_s=duration_s, total_s=total_s)


def write_plot(out, arm_values, pooled):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FixedLocator, FuncFormatter

    fig, (dist, duration) = plt.subplots(1, 2, figsize=(10, 4.2), layout="constrained")
    colors = dict(A0="#2463A0", V2A1="#B54A28")
    right = max(10, math.ceil(max(float(v.max()) for v in arm_values.values())))
    grid = np.unique(np.r_[np.linspace(0, right, 481), THRESHOLDS])
    for arm, values in arm_values.items():
        values.sort()
        frac = (len(values) - values.searchsorted(grid.astype(values.dtype), side="right")) / len(values)
        dist.plot(grid[frac > 0], frac[frac > 0], label=arm, color=colors[arm])
        sat_share = (len(values) - values.searchsorted(SATURATION, side="left")) / len(values)
        if sat_share:
            dist.scatter(SATURATION, sat_share, color=colors[arm], s=16, zorder=3)
        dur = np.sort(pooled[arm])
        if len(dur):
            grid_duration = np.unique(dur)
            duration.step(grid_duration, (len(dur) - dur.searchsorted(grid_duration, side="left")) / len(dur),
                          where="pre", label=arm, color=colors[arm])
    for value, label in ((DRAC_TH, "3.4 threshold"), (SATURATION, "9.0 saturation")):
        dist.axvline(value, ls="--", c="0.55", lw=0.8)
        align = "right" if value == SATURATION else "left"
        dist.annotate(label, xy=(value, 1), xycoords=("data", "axes fraction"),
                      xytext=(-4 if align == "right" else 4, -5), textcoords="offset points",
                      ha=align, va="top", fontsize=8, color="0.35")
    dist.set(xlabel="DRAC threshold (m/s²)", ylabel="Share of observed vehicle-time above threshold", yscale="log")
    duration.set(xlabel="Observed episode duration (s)", ylabel="Share of episodes lasting at least this long",
                 yscale="log", xscale="log")
    duration.xaxis.set_major_locator(FixedLocator([0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10]))
    duration.xaxis.set_major_formatter(FuncFormatter(lambda x, _: f"{x:g}"))
    for ax in (dist, duration):
        ax.yaxis.set_major_formatter(FuncFormatter(lambda y, _: f"{100 * y:g}%"))
        ax.grid(axis="y", alpha=0.2)
        ax.legend(frameon=False)
    fig.savefig(out / "distribution.pdf")
    fig.savefig(out / "distribution.png", dpi=170)
    plt.close(fig)


def clean_json(value):
    if isinstance(value, dict):
        return {k: clean_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_json(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--runs", type=Path, nargs="+", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args()
    reference = keyed_rows([args.reference])
    actual = keyed_rows(args.runs)
    expected = {(arm, 240) for arm in ARMS} if args.validate_only else set(reference)
    if set(actual) != expected:
        raise ValueError(f"Unexpected run set. Missing {sorted(expected - set(actual))}; "
                         f"extra {sorted(set(actual) - expected)}")
    args.out.mkdir(parents=True, exist_ok=True)
    rows = []
    events = []
    alt = {arm: [] for arm in ARMS}
    values = {arm: [] for arm in ARMS}
    for key, (run, trajectory) in sorted(actual.items()):
        result = per_run(run, reference[key][0], trajectory, not args.validate_only)
        if args.validate_only:
            rows.append(result)
        else:
            row, raw, historical, drac = result
            rows.append(row)
            events.extend(raw)
            alt[key[0]].extend(historical)
            values[key[0]].append(drac)
        print(f"Validated {key[0]} s{key[1]}", flush=True)
    summary = dict(runs=rows, n=len(rows))
    if not args.validate_only:
        keys = dict(
            edi=lambda r: r["edi"], zone_s=lambda r: r["zone_frames"] * DT,
            mean_drac=lambda r: r["mean_drac"], p99=lambda r: r["quantiles"]["0.99"],
            p999=lambda r: r["quantiles"]["0.999"],
            high_s=lambda r: r["thresholds"]["3.4"] * DT,
            high_share=lambda r: r["threshold_shares"]["3.4"],
            saturated_s=lambda r: r["saturated_frames"] * DT,
            saturated_share=lambda r: r["sat_share"],
            event_n=lambda r: r["episodes"]["n"], event_rate=lambda r: r["episodes"]["rate"],
            mean_s=lambda r: r["episodes"]["mean_s"],
            duration_p90=lambda r: r["episodes"]["duration"]["0.9"],
            peak_p90=lambda r: r["episodes"]["peak"]["0.9"],
            alt_event_n=lambda r: r["historical"]["n"], alt_event_rate=lambda r: r["historical"]["rate"],
            alt_mean_s=lambda r: r["historical"]["mean_s"],
            alt_duration_p90=lambda r: r["historical"]["duration"]["0.9"],
        )
        for threshold in map(str, THRESHOLDS):
            keys[f"above_{threshold}_s"] = lambda r, th=threshold: r["thresholds"][th] * DT
            keys[f"above_{threshold}_share"] = lambda r, th=threshold: r["threshold_shares"][th]
        summary["paired"] = {k: paired(rows, f) for k, f in keys.items()}
        arm_values = {arm: np.concatenate(v) for arm, v in values.items()}
        arm_events = {arm: [event for event in events if event["arm"] == arm] for arm in ARMS}
        summary["pooled"] = {}
        for arm in ARMS:
            group = [row for row in rows if row["arm"] == arm]
            drac = arm_values[arm]
            summary["pooled"][arm] = dict(
                zone_frames=len(drac), initial_zone_frames=sum(r["initial_zone_frames"] for r in group),
                thresholds={str(t): sum(r["thresholds"][str(t)] for r in group) for t in THRESHOLDS},
                saturated_frames=sum(r["saturated_frames"] for r in group),
                saturated_edi=sum(r["saturated_edi"] for r in group),
                edi=sum(r["edi"] for r in group), mean_drac=float(drac.mean(dtype=np.float64)),
                quantiles=q_summary(drac, QUANTILES),
                episodes=event_summary(arm_events[arm], len(drac)),
                historical=event_summary(alt[arm], len(drac), merged=True),
            )
        summary["pooled_episode_time_difference"] = episode_time_difference(
            *(summary["pooled"][arm]["episodes"] for arm in ARMS)
        )
        with (args.out / "episodes.csv").open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=EVENT_FIELDS)
            writer.writeheader()
            writer.writerows(events)
        write_plot(args.out, arm_values,
                   {arm: [row["duration_s"] for row in arm_events[arm]] for arm in ARMS})
    name = "validation.json" if args.validate_only else "summary.json"
    (args.out / name).write_text(json.dumps(clean_json(summary), indent=2, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
