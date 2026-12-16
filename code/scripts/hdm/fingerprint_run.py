"""端到端指纹：跑一次仿真，输出所有运动学数组的 sha256，用于优化前后逐位对比。"""

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]

import hashlib
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_076_periodic as R  # noqa: E402

arm = sys.argv[1] if len(sys.argv) > 1 else "00"
seed = int(sys.argv[2]) if len(sys.argv) > 2 else 0
L = float(sys.argv[3]) if len(sys.argv) > 3 else 1500.0
obs = float(sys.argv[4]) if len(sys.argv) > 4 else 10.0
tag = sys.argv[5] if len(sys.argv) > 5 else "run"

out, res = R.run_one(arm, seed, obs=obs, L=L, hw=50.0, lane_change=False, controller=True)

fp = {}
for key in ("hist_x", "hist_v", "hist_a", "hist_lane", "min_gap", "max_drac"):
    arr = res.get(key)
    if arr is None:
        continue
    a = np.ascontiguousarray(np.asarray(arr))
    fp[key] = {
        "shape": list(a.shape),
        "sha256": hashlib.sha256(a.tobytes()).hexdigest(),
    }
fp["summary"] = {k: out[k] for k in ("min_gap", "max_drac", "contact_frames", "edi") if k in out}

p = Path(str(_repo / f"code/outputs/replay/aad-073/fp_{tag}.json"))
p.write_text(json.dumps(fp, ensure_ascii=False, indent=1), encoding="utf-8")
for k, v in fp.items():
    if isinstance(v, dict) and "sha256" in v:
        print(f"  {k:10s} {v['shape']} {v['sha256'][:20]}")
    else:
        print(f"  {k:10s} {v}")
print("saved", p)
