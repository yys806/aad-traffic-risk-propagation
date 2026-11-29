"""profile：接控制器后到底慢在哪。跑小规模（90 车 × 10 s）看热点。"""
import cProfile
import pstats
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_076_periodic as R  # noqa: E402

pr = cProfile.Profile()
pr.enable()
out, res = R.run_one("00", 0, obs=10.0, L=1500.0, hw=50.0, lane_change=False, controller=True)
pr.disable()

print(f"elapsed={out['elapsed_s']}s  N={out['N']}")
st = pstats.Stats(pr)
st.sort_stats("cumulative").print_stats(12)