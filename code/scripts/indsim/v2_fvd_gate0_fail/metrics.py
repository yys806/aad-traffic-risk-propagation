"""Frozen AAD risk measures and hand-calculated synthetic-trajectory tests."""

from dataclasses import dataclass
import unittest

import numpy as np

from scenario import DT, RING, SOURCE


DRAC_TH = 3.4
EXCESS_CAP = 5.6
FAR_LO = 400.0
FAR_HI = 1500.0


def pair_risk(gap, closing):
    """Calculate DRAC and TTC for positive-gap closing pairs only."""
    valid = (gap > 0) & (closing > 0) & np.isfinite(gap)
    drac = np.zeros_like(gap, dtype=float)
    ttc = np.full_like(gap, np.inf, dtype=float)
    np.divide(closing**2 / 2, gap, where=valid, out=drac)
    np.divide(gap, closing, where=valid, out=ttc)
    return drac, ttc


@dataclass
class FarMetrics:
    """Accumulate post-warm vehicle frames in the fixed far-field window."""

    anchor: float
    frames: int = 0
    source_lane_frames: int = 0
    source_lane_exceedances: int = 0
    drac_sum: float = 0.0
    excess_sum: float = 0.0
    ttc_15_frames: int = 0
    ttc_20_frames: int = 0
    peak_drac: float = 0.0

    def sample(self, x, primary_lane, drac, primary_ttc):
        """Use one DRAC and one primary-lane TTC observation per vehicle."""
        upstream = (self.anchor - x) % RING
        inside = (upstream > FAR_LO) & (upstream <= FAR_HI)
        inside[SOURCE] = False
        values = drac[inside]
        on_source_lane = primary_lane[inside] == 0
        exceedances = values > DRAC_TH
        self.frames += values.size
        self.source_lane_frames += int(np.count_nonzero(on_source_lane))
        self.source_lane_exceedances += int(np.count_nonzero(on_source_lane & exceedances))
        self.drac_sum += float(values.sum())
        self.excess_sum += float(np.clip(values - DRAC_TH, 0, EXCESS_CAP).sum())
        self.peak_drac = max(self.peak_drac, float(values.max(initial=0)))
        ttc = primary_ttc[inside]
        self.ttc_15_frames += int(np.count_nonzero(ttc < 1.5))
        self.ttc_20_frames += int(np.count_nonzero(ttc < 2.0))

    def result(self):
        """Return the frozen EDI and diagnostic measures with exposure denominators."""
        return {
            "edi_far": DT * self.excess_sum,
            "frac_over_34": (self.source_lane_exceedances / self.source_lane_frames
                             if self.source_lane_frames else None),
            "source_lane_frames": self.source_lane_frames,
            "source_lane_exceedances": self.source_lane_exceedances,
            "drac_mean": self.drac_sum / self.frames if self.frames else None,
            "drac_max_far": self.peak_drac,
            "ttc_wide_15": DT * self.ttc_15_frames,
            "ttc_wide_20": DT * self.ttc_20_frames,
            "far_vehicle_seconds": DT * self.frames,
        }


class MetricsTests(unittest.TestCase):
    def test_closing_pairs(self):
        gap = np.array([9., 9., 9., 0., -1., np.inf])
        closing = np.array([9., 0., -9., 9., 9., 9.])
        drac, ttc = pair_risk(gap, closing)
        np.testing.assert_array_equal(drac, [4.5, 0, 0, 0, 0, 0])
        np.testing.assert_array_equal(ttc, [1, np.inf, np.inf, np.inf, np.inf, np.inf])

    def test_two_frames_with_wrapped_window(self):
        stats = FarMetrics(anchor=100)
        # Distances: source excluded, then 400, 1500, 500, 1501, 600 and 800 m.
        x = np.array([14_400., 14_700., 13_600., 14_600., 13_599., 14_500., 14_300.])
        lane = np.array([0, 0, 0, 1, 0, 0, 0])
        ttc = np.array([.5, .5, 1., 1.5, .5, 2., 1.75])
        stats.sample(x, lane, np.array([99., 99., 10., 3.4, 99., 4.4, 0.]), ttc)
        stats.sample(x, lane, np.array([99., 99., 9., 0., 99., 3.4, 0.]), ttc)
        result = stats.result()
        self.assertAlmostEqual(result["edi_far"], .05 * (5.6 + 1 + 5.6))
        self.assertAlmostEqual(result["drac_mean"], (10 + 3.4 + 4.4 + 9 + 3.4) / 8)
        self.assertEqual(result["frac_over_34"], 3 / 6)
        self.assertAlmostEqual(result["ttc_wide_15"], .10)
        self.assertAlmostEqual(result["ttc_wide_20"], .30)
        self.assertAlmostEqual(result["far_vehicle_seconds"], .40)

    def test_empty_exposure(self):
        result = FarMetrics(anchor=0).result()
        self.assertEqual(result["edi_far"], 0)
        self.assertIsNone(result["frac_over_34"])
        self.assertIsNone(result["drac_mean"])


if __name__ == "__main__":
    unittest.main()
