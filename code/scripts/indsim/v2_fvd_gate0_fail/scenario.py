"""Initial conditions and prescribed source speed for AAD Gate-0."""

from dataclasses import dataclass

import numpy as np


RING = 15_000.0
SIDE_HW = 80.0
VEHICLES = 709
LANES = 3
CAR_LENGTH = 5.0
DT = 0.05
WARM = 20.0
OBS = 300.0
RAMP = 6.0
HOLD = 120.0
EVENT_SPEED = 3.0
SOURCE = 0


@dataclass(frozen=True)
class FVD:
    """Longitudinal parameters and the task's optimal-speed law."""

    v_max: float = 32.0
    kappa: float = 0.85
    velocity_gain: float = 0.50
    s0_v: float = 20.0

    def optimal_speed(self, gap):
        """Evaluate V at bumper-to-bumper gaps in metres."""
        return self.v_max * (np.tanh(gap / self.s0_v - 2) + np.tanh(2)) / 2

    def slope(self, gap):
        """Evaluate V' for the continuous-time equilibrium check."""
        shape = np.tanh(gap / self.s0_v - 2)
        return self.v_max / (2 * self.s0_v) * (1 - shape**2)


def lane_counts(hw):
    """Keep the source count and share the fixed-total remainder across side lanes."""
    source_count = round(RING / hw)
    nominal_side = round(RING / SIDE_HW)
    extra, remainder = divmod(VEHICLES - source_count - 2 * nominal_side, 2)
    return source_count, nominal_side + extra + remainder, nominal_side + extra


def initial_state(hw, model):
    """Tile each lane around the entire ring and start it at its FVD equilibrium."""
    positions, lanes, speeds = [], [], []
    for lane, count in enumerate(lane_counts(hw)):
        pitch = RING / count
        positions.append(pitch * (np.arange(count) + lane / LANES))
        lanes.append(np.full(count, lane, dtype=int))
        speeds.append(np.full(count, model.optimal_speed(pitch - CAR_LENGTH)))
    x = (np.concatenate(positions) + 0.65 * RING) % RING
    return x, np.concatenate(lanes), np.concatenate(speeds)


def source_speed(t, start_speed):
    """Return the v2 prescribed speed, or None outside the forcing interval."""
    elapsed = t - WARM
    if 0 <= elapsed < RAMP:
        return start_speed + (EVENT_SPEED - start_speed) * elapsed / RAMP
    if RAMP <= elapsed < RAMP + HOLD:
        return EVENT_SPEED
    if RAMP + HOLD <= elapsed <= 2 * RAMP + HOLD:
        return EVENT_SPEED + (start_speed - EVENT_SPEED) * (elapsed - RAMP - HOLD) / RAMP
    return None
