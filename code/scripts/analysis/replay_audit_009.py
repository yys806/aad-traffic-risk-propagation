"""Report realized action balance and supplemental risk metrics without new runs."""

from pathlib import Path

import numpy as np
import pandas as pd

from controller_results_007 import DRAC_CAP, DRAC_TH, DT
from eta_attribution_009 import ACCEPTED, OUT, sidecar, signed_distance
from results_eta_009 import COMPARISONS
from run_controller_007 import file_write, hashfile, read
from run_eta_009 import DESIGN, RUNS


def starts_of(rows):
    return pd.DataFrame(rows, columns=['vid', 'time', 'dist']).set_index('vid')


def compare_starts(a, b):
    joint = a.join(b, lsuffix='_a', rsuffix='_b', how='inner')
    dt = joint.time_a - joint.time_b
    dx = signed_distance(joint.dist_a, joint.dist_b)
    inside_a = joint.dist_a.between(400, 1500, inclusive='right')
    inside_b = joint.dist_b.between(400, 1500, inclusive='right')
    return dict(start_a=a.shape[0], start_b=b.shape[0], shared=len(joint),
                simultaneous=int((dt.abs() < 1.e-8).sum()),
                within_85m=int((np.abs(dx) <= 85.).sum()),
                changed_zone=int((inside_a != inside_b).sum()),
                median_time_a=a.time.median(), median_time_b=b.time.median(),
                shared_median_abs_time=float(dt.abs().median()),
                shared_median_abs_distance=float(np.median(np.abs(dx))) if len(joint) else np.nan)


def main():
    verified = read(OUT/'replay_batch_results.json')
    manifest = read(OUT/'replay_batch.json')
    assert verified['verified'] and manifest['passed']
    assert verified['phase'] == hashfile(OUT/'replay_batch.json')
    assert verified['spec'] == hashfile(DESIGN)
    for name, digest in verified['files'].items():
        assert hashfile(OUT/name) == digest, name
    index = pd.read_csv(ACCEPTED/'people.csv').query("arm in ['L2','L3'] and started")
    starts = {(a, s): group.rename(columns={'start_s':'time'}).set_index('vid')[['time','dist']]
              for (a, s), group in index.groupby(['arm','seed'])}
    raw = {(row['arm'], row['seed']): row for row in manifest['rows']}
    design = read(DESIGN)
    balance = []
    for label, a, b in COMPARISONS[:6]:
        for s, spec in design['planned'].items():
            seed = int(s)
            matched = [starts_of(raw[key]['starts']) if key in raw else starts.get(key)
                       for key in ((a, seed),(b, seed))]
            aa, bb = matched
            if aa is None or bb is None:
                continue
            z = compare_starts(aa, bb)
            if label in ('Late-Early','Inside-Near'):
                assert len(aa) == len(bb) == 1
                dist_a, dist_b = aa.dist.item(), bb.dist.item()
                z.update(start_clock_delta=aa.time.item()-bb.time.item(),
                         start_distance_delta=dist_a-dist_b, dist_a=dist_a, dist_b=dist_b)
                sa, sb = (spec['micro'][p] for p in (a, b))
                z.update({k+'_abs_delta':abs(sa[k]-sb[k]) for k in design['match_scale']})
                if label == 'Late-Early':
                    assert z['shared'] == 1 and z['start_clock_delta'] == 3 and abs(dist_a-dist_b) <= 85.
                else:
                    assert z['shared'] == 0 and z['start_clock_delta'] == 0 and dist_a-dist_b >= 200.
            balance.append(dict(contrast=label, seed=seed, **z))

    replay = pd.read_csv(OUT/'replay_batch_outcomes.csv')
    extra = {}
    for row in replay.itertuples(index=False):
        entry = (row.source_arm, row.seed)
        if entry not in extra:
            path = RUNS/f'{row.source_arm}_{row.seed}.npz'
            with np.load(sidecar(path,'_detail.npz')) as data:
                d = data['drac']
            assert np.isfinite(d).all() and abs(len(d)*DT-row.exposure)<1.e-8
            extra[entry] = (float((d >= DRAC_CAP+DRAC_TH).sum()*DT), *np.quantile(d,[.99,.999]))
    replay[['saturation_time','p99','p999']] = [extra[(r.source_arm,r.seed)] for r in replay.itertuples(index=False)]
    replay['high_share'] = replay.high_time / replay.exposure
    replay['excess_mean'] = replay.edi / replay.high_time.where(replay.high_time > 0.)
    base = pd.read_csv(ACCEPTED/'metrics.csv').query("arm in ['A0','L2','L3','B1L2','B1L3']")
    outcomes = pd.concat([replay,base],ignore_index=True).set_index(['arm','seed'],verify_integrity=True)
    metrics = ['saturation_time','high_share','excess_mean','p99','p999',
               *[f'{m}_{t}{s}' for m in ('tet','tit') for t in ('1','1.5','2') for s in ('_rate','_same')]]
    table = []
    influence = []
    rng = np.random.default_rng(9009)
    for label,a,b in COMPARISONS+[('L2-L3','L2','L3'),('B1L2-B1L3','B1L2','B1L3')]:
        shared = outcomes.loc[a].join(outcomes.loc[b],how='inner',lsuffix='_a',rsuffix='_b')
        edi = shared.edi_a-shared.edi_b
        for seed, value in edi.items():
            influence.append(dict(contrast=label,seed=seed,n=len(edi),edi_delta=value,
                                  avg_excluding_seed=(edi.sum()-value)/(len(edi)-1) if len(edi)>1 else np.nan))
        for sample, subset in [('all',shared),('no_contact',shared[(shared.contact_a==0)&(shared.contact_b==0)])]:
            for m in metrics:
                actual = subset[[m+'_a',m+'_b']].dropna()
                delta = (actual[m+'_a'] - actual[m+'_b']).to_numpy()
                if not len(delta):
                    continue
                ix = rng.integers(0,len(delta),size=(20000,len(delta)))
                lo,hi = np.quantile(delta[ix].mean(axis=1),[.025,.975])
                table.append(dict(contrast=label,sample=sample,metric=m,n=len(delta),
                                  mean_a=actual[m+'_a'].mean(),mean_b=actual[m+'_b'].mean(),mean=delta.mean(),lo=lo,hi=hi))
    files = {}
    for name, rows in [('replay_batch_action_balance.csv',balance),('replay_batch_risk_supplement.csv',table),
                       ('replay_batch_edi_influence.csv',influence)]:
        path = OUT/name
        pd.DataFrame(rows).to_csv(path,index=False)
        files[name] = hashfile(path)
    file_write(OUT/'replay_batch_supplement.json',dict(verified=True,files=files,
               input=hashfile(OUT/'replay_batch_results.json'),script=hashfile(Path(__file__))))


if __name__ == '__main__':
    main()
