"""Check the boundary precision of new runs against the archived A0 format."""
import numpy as np
import pandas as pd

from edi_metrics import edi_excess
from evaluate_controller_007 import BASE_ROWS, zone_of
from run_controller_007 import OUT, RUNS, file_write, hashfile, read


def check():
    affected=[]
    for p in sorted(RUNS.glob('*_run.json')):
        r=read(p)
        if r['arm']=='A0' or not r['zone_precision_diffs']:
            continue
        tag=f"{r['arm']}_{r['seed']}"
        with np.load(RUNS/f'{tag}.npz') as z:
            d=z['drac'][zone_of(z['x'])]
        with np.load(RUNS/f'{tag}_detail.npz') as z:
            dd=(edi_excess(d).sum()-edi_excess(z['drac']).sum())*.05
        affected.append(dict(arm=r['arm'],seed=r['seed'],diff_carframes=r['zone_precision_diffs'],
                             coarse_minus_exact_edi=dd))
    m=pd.DataFrame(affected,columns=['arm','seed','diff_carframes','coarse_minus_exact_edi'])
    output=OUT/'archive_precision_check.csv'
    m.to_csv(output,index=False)
    b=pd.read_csv(BASE_ROWS).query("arm=='A0'")
    drift=float(m.coarse_minus_exact_edi.abs().max()) if len(m) else 0.
    assert drift<.01
    r=dict(reference_rows=len(b),boundary_diff_carframes=int(m.diff_carframes.sum()),
           max_edi_abs_change_mps=drift, a0_tet_mean_bracket_width_car_s={
               t:float((b['tet_max_'+t]-b['tet_min_'+t]).mean()) for t in ('1','1.5','2')},
           source_sha=hashfile(BASE_ROWS),table_sha=hashfile(output))
    file_write(OUT/'archive_precision_check.json',r)
    print(r)


if __name__=='__main__':
    check()
