"""Independent one-dimensional FVD engine with three-lane occupancy."""

import numpy as np

from metrics import FarMetrics, pair_risk
from scenario import (CAR_LENGTH, DT, FVD, LANES, OBS, RING, SOURCE, VEHICLES,
                      WARM, initial_state, source_speed)


DECISION_STEPS = round(0.5 / DT)
TRANSITION_STEPS = round(3.0 / DT)
COOLDOWN_STEPS = round(6.0 / DT)
SPEED_GAIN = 2.0
GAP_GAIN = 5.0
TTC_MIN = 6.0


def ordered_occupants(x, lane, target):
    """Return position-sorted occupants including reservations in a second lane."""
    by_position = np.argsort(x, kind="stable")
    return [by_position[(lane[by_position] == i) | (target[by_position] == i)]
            for i in range(LANES)]


def leader_geometry(x, orders):
    """Return per-lane leader IDs and signed net gaps for the occupied pairs."""
    leaders = np.tile(np.arange(x.size), (LANES, 1))
    gaps = np.full((LANES, x.size), np.inf)
    for lane_id, order in enumerate(orders):
        if order.size < 2:
            continue
        distances = np.diff(x[order], append=x[order[0]] + RING)
        leaders[lane_id, order] = np.roll(order, -1)
        gaps[lane_id, order] = distances - CAR_LENGTH
    return leaders, gaps


def start_lane_changes(candidates, x, v, lane, target, orders, speed_limit, model):
    """Accept adjacent moves sequentially so later moves see earlier reservations."""
    started = []
    for car in candidates:
        current_lane = lane[car]
        current = orders[current_lane]
        if current.size < 2:
            continue
        own_index = np.flatnonzero(current == car)[0]
        lead_cur = current[(own_index + 1) % current.size]
        lead_speed = v[lead_cur]
        if lead_speed >= speed_limit[car]:
            continue
        gap_cur = x[lead_cur] - x[car]
        if own_index == current.size - 1:
            gap_cur += RING
        gap_cur -= CAR_LENGTH

        best, best_score, best_insert = -1, (-np.inf, -np.inf), 0
        for side in range(max(0, current_lane - 1), min(LANES, current_lane + 2)):
            if side == current_lane:
                continue
            order = orders[side]
            insert = int(np.searchsorted(x[order], x[car]))
            front, rear, lead_tgt_speed, rear_speed = np.inf, np.inf, model.v_max, 0.0
            if order.size:
                leader, follower = order[insert % order.size], order[insert - 1]
                front = (x[leader] - x[car]) % RING - CAR_LENGTH
                rear = (x[car] - x[follower]) % RING - CAR_LENGTH
                lead_tgt_speed, rear_speed = v[leader], v[follower]
            if (front <= 0 or rear <= 0 or lead_tgt_speed - lead_speed < SPEED_GAIN
                    or front < gap_cur + GAP_GAIN):
                continue
            # gap / closing >= TTC_MIN for closing pairs, infinite TTC otherwise.
            if front < TTC_MIN * (v[car] - lead_tgt_speed) or rear < TTC_MIN * (rear_speed - v[car]):
                continue
            score = (lead_tgt_speed, front)
            if score > best_score:
                best, best_score, best_insert = side, score, insert
        if best != -1:
            target[car] = best
            orders[best] = np.insert(orders[best], best_insert, car)
            started.append(car)
    return np.asarray(started, dtype=int)


def swept_gaps(gaps, leaders, v, next_v, displacement):
    """Find minimum pair gaps over the step, including crossings and interior minima."""
    end_gap = gaps + displacement[leaders] - displacement
    minimum = np.minimum(gaps, end_gap)
    rate0, rate1 = v[leaders] - v, next_v[leaders] - next_v
    turns = (rate0 < 0) & (rate1 > 0)
    elapsed = DT * (-rate0[turns]) / (rate1[turns] - rate0[turns])
    minimum[turns] = gaps[turns] + 0.5 * rate0[turns] * elapsed
    return minimum


def run(hw, seed, delta_v_th, src=True, model=FVD()):
    """Simulate one A0 case and return full-run safety and observation metrics."""
    x, lane, v = initial_state(hw, model)
    rng = np.random.default_rng(seed)
    speed_limit = model.v_max - delta_v_th * rng.uniform(0.7, 1.3, x.size)
    phases = rng.integers(DECISION_STEPS, size=x.size)
    priority = rng.permutation(np.arange(1, x.size))  # 0 is locked even in the no-event control.
    by_phase = [priority[phases[priority] == phase] for phase in range(DECISION_STEPS)]
    ids = np.arange(x.size)
    target = np.full(x.size, -1, dtype=int)
    finish = np.full(x.size, -1, dtype=int)
    eligible_at = np.zeros(x.size, dtype=int)
    warm_step = round(WARM / DT)
    end_step = round((WARM + OBS) / DT)
    counts = np.zeros((LANES, LANES), dtype=int)
    all_starts = contacts = 0
    min_gap = np.inf
    first_contact = None
    speed_sum = low_speed_frames = passages = 0
    start_speed = None

    for step in range(end_step + 1):
        arrived = finish == step
        lane[arrived] = target[arrived]
        target[arrived] = -1
        if step == warm_step:
            stats = FarMetrics(anchor=float(x[SOURCE]))
            start_speed = float(v[SOURCE])

        orders = ordered_occupants(x, lane, target)
        if step < end_step:
            candidates = by_phase[step % DECISION_STEPS]
            ready = (step >= eligible_at[candidates]) & (v[candidates] < speed_limit[candidates])
            started = start_lane_changes(candidates[ready], x, v, lane, target, orders, speed_limit, model)
            finish[started] = step + TRANSITION_STEPS
            eligible_at[started] = finish[started] + COOLDOWN_STEPS
            all_starts += started.size
            if step >= warm_step:
                np.add.at(counts, (lane[started], target[started]), 1)

        leaders, gaps = leader_geometry(x, orders)
        if step >= warm_step:
            drac, _ = pair_risk(gaps, v - v[leaders])
            _, ttc = pair_risk(gaps[lane, ids], (v - v[leaders])[lane, ids])
            stats.sample(x, lane, drac.max(axis=0), ttc)
            speed_sum += float(v.sum())
            low_speed_frames += int(np.count_nonzero(v < 5))
        if step == end_step:
            break

        # In a transition, apply the more restrictive of the two FVD responses.
        # Infinite gaps mark empty lanes or a sole occupant, never a finite leader.
        accel = model.kappa * (model.optimal_speed(gaps) - v) + model.velocity_gain * (v[leaders] - v)
        chosen = accel[lane, ids].copy()
        active = target >= 0
        chosen[active] = np.minimum(chosen[active], accel[target[active], ids[active]])
        next_v = np.maximum(0, v + chosen * DT)
        if src and step >= warm_step:
            prescribed = source_speed((step + 1) * DT, start_speed)
            if prescribed is not None:
                next_v[SOURCE] = prescribed
        displacement = (v + next_v) * (DT / 2)
        swept = swept_gaps(gaps, leaders, v, next_v, displacement)
        min_gap = min(min_gap, float(swept.min()))
        occupied_pair_touches = swept <= 0
        if occupied_pair_touches.any():
            side, followers = np.nonzero(occupied_pair_touches)
            pairs = np.stack((followers, leaders[side, followers]), axis=1)
            contacts += np.unique(np.sort(pairs, axis=1), axis=0).shape[0]
            if first_contact is None:
                first = np.unravel_index(swept.argmin(), swept.shape)
                first_contact = [step * DT, int(first[0]), int(first[1]), int(leaders[first])]

        if step >= warm_step:
            distance_to_anchor = (stats.anchor - x[1:]) % RING
            passages += int(np.count_nonzero((distance_to_anchor > 0) & (distance_to_anchor <= displacement[1:])))
        x, v = (x + displacement) % RING, next_v

    observed_starts = int(counts.sum())
    vehicle_frames = (end_step - warm_step + 1) * x.size
    return {
        "contact": contacts,
        "min_gap": min_gap,
        "first_contact": first_contact,
        **stats.result(),
        "lane_changes": observed_starts,
        "lane_changes_per_veh": observed_starts / VEHICLES,
        "lane_changes_warmup": all_starts - observed_starts,
        "lane_changes_by_origin_target": counts.tolist(),
        "mean_speed": speed_sum / vehicle_frames,
        "frac_speed_below_5": low_speed_frames / vehicle_frames,
        "anchor_passages": passages,
    }
