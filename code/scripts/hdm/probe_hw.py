import sys
import numpy as np
sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import run_070a_v7_smoke as M

hw = float(sys.argv[1])
seed = int(sys.argv[2]) if len(sys.argv) > 2 else 0
M.N_VEH = 100
M.OBSERVE = 360.0
M.HW = hw
M.SEED = seed
r = M.run_arm("(0,0)", event=False, msg_kind=None, verbose=False)
mg = np.asarray(r["res"]["min_gap"], dtype=float)
drac = np.asarray(r["res"]["max_drac"], dtype=float)[1:]
first = int(np.argmax(mg < 0)) if (mg < 0).any() else None
print("HW=%.0f seed=%d min_gap=%.4f first_neg_frame=%s max_drac=%.3f infeasible=%d"
      % (hw, seed, mg.min(), first, float(np.nanmax(drac)), r["hook"].infeasible_steps))
