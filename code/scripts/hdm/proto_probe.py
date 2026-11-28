"""按 Claude 方案重定延迟分解：总延迟回到 1.0 s（人 0.75 + 车 0.25）。

HDM 的 Tprime 在模型里就是「看到情况→真正开始减速」的全部延迟（模型没有执行器层），
所以 0.3.5 标定出来的 Tprime=1.0 本来就是总延迟。再叠 0.5 s 执行器等于算到 1.5 s。

用法：
  python proto_probe.py <Tprime> <tau> <T_act> <hw> <arm:00|10|11> <seed> <事件:0|1>
"""
import sys

import numpy as np

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import controller_v7 as C
import run_070a_v7_smoke as M
import hdm_core_v3 as V3

TPRIME = float(sys.argv[1])
TAU = float(sys.argv[2])
TACT = float(sys.argv[3])
HW = float(sys.argv[4])
ARM = sys.argv[5]
SEED = int(sys.argv[6])
EVENT = sys.argv[7] == "1"

N = 100
OBS = 180.0

M.N_VEH = N
M.OBSERVE = OBS
M.HW = HW
M.SEED = SEED
M.V_TARGET = 0.0      # 6 s 刹停
M.RAMP = 6.0


def patched_ctl():
    return C.ControllerV7(
        eligible_vehicles=range(1, N),
        config=C.ControllerConfig(
            factor=0.70, dt=M.DT, tau_act=TAU, T_act=TACT,
            a_min=-9.0, a_max=1.0, delta_a=0.05,
        ),
    )


M._controller = patched_ctl

# run_arm 里 Tprime 写死 1.0，包一层
real_run = M.V3.run


def patched_run(**kw):
    kw["Tprime"] = TPRIME
    return real_run(**kw)


M.V3.run = patched_run

arm_map = {
    "00": ("(0,0)", False, None),
    "10": ("(1,0)", True, None),
    "11": ("(1,1)", True, "RISK"),
}
arm, ev, mk = arm_map[ARM]
r = M.run_arm(arm, event=ev, msg_kind=mk, verbose=False)
res = r["res"]
k_src = int(round(M.WARM / M.DT))
mg = np.asarray(res["min_gap"], dtype=float)[1:]
drac = np.asarray(res["max_drac"], dtype=float)[1:]

n_glob = n_zone = 0
if ev:
    x_src = float(r["record"]["x_src"])
    segs = V3.extract_segments(res, k_src, cars=list(range(1, N)))
    n_glob = len(segs)
    n_zone = len([s for s in segs if x_src - 2000.0 <= s[3] <= x_src])

verdict = "撞" if mg.min() < 0 else "干净"
print(f"T'={TPRIME:.2f} tau={TAU:.2f} T={TACT:.2f} hw={HW:.0f} {arm} seed={SEED}  "
      f"最小净距={float(np.nanmin(mg)):8.2f}  max_drac={float(np.nanmax(drac)):7.2f}  "
      f"全局段={n_glob:3d} 区内段={n_zone:3d}  "
      f"infeasible={r['hook'].infeasible_steps:3d}  → {verdict}", flush=True)
