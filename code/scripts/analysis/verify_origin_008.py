"""Cross-check the merged table, lane transitions, exposure and changed decision paths."""
from pathlib import Path
import platform,subprocess
import numpy as np
import pandas as pd
from origin_scope_008 import OUT,RUNS,RAW,check,read,hashfile,file_write
from run_origin_008 import saved,revision
from edi_metrics import DT,edi_excess,zone_mask

def table(name,folder=OUT):
    return pd.read_csv(folder/f'{name}.csv',float_precision='round_trip')

def main():
    check()
    assert not subprocess.check_output(['git','diff','HEAD','--name-only','--','code/scripts/hdm'])
    assert not list(RUNS.glob('*.partial*'))
    assert len(list(RUNS.glob('*_run.json')))==6
    assert read(OUT/'all_checks.json')['version']==revision()
    keys=['arm','seed']
    idx=table('index').set_index(keys)
    prior=table('index',RAW).set_index(keys)
    met=table('metrics').set_index(keys)
    m0=table('metrics',RAW).set_index(keys)
    assert idx.index.is_unique and len(idx)==200 and idx.replaced.sum()==6
    assert idx.index[idx.replaced].equals(table('scope').query('expired>0').set_index(keys).sort_index().index)
    same=idx.index[~idx.replaced]
    assert prior.loc[same].equals(idx.loc[same,prior.columns])
    pd.testing.assert_frame_equal(m0.loc[same],met.loc[same],check_exact=True)
    hits=['arm','seed','car1','car2','frame','zone_car1','zone_car2']
    def contact_set(folder):
        t=table('contact_pairs',folder)
        assert not t.duplicated(hits).any()
        return set(t[hits].itertuples(index=False,name=None))
    assert contact_set(OUT)==contact_set(RAW)
    p=table('people')
    p0=table('people',RAW)
    both=p.merge(p0,on=keys+['vid'],suffixes=('','_old'),validate='1:1')
    assert len(both)==len(p)==len(p0)
    assert (both.issued==both.issued_old).all()
    assert np.allclose(both.order_s,both.order_s_old,equal_nan=True,rtol=0,atol=1.e-10)
    assert (both.origin_expired==both.off_target_old).all()
    change=both.started!=both.started_old
    moved=(both.start_s-both.start_s_old).abs()>.001
    both.loc[change|moved,keys+['vid','order_s','origin_expired','pending_old','start_s_old','start_s','dist','dist_old']].to_csv(OUT/'changed_starts.csv',index=False)
    assert (p.loc[p.started,'from_lane']==0).all() and (p.loc[p.started,'to_lane']==1).all()
    assert not p.off_target.any()
    p.loc[p.started,keys+['vid','order_s','order_eta','start_s','wait_s','from_lane','to_lane','dist','in_zone','finished']].to_csv(OUT/'execution_check.csv',index=False)
    checks=[]
    for (a,s),e in idx[idx.replaced].iterrows():
        old=Path(prior.loc[(a,s),'path'])
        path=Path(e.path)
        assert saved(a,s) and hashfile(old)==prior.loc[(a,s),'sha256']
        assert hashfile(path)==e.sha256 and hashfile(Path(e.receipt))==e.receipt_hash
        with np.load(old.with_name(old.stem+'_detail.npz')) as left,np.load(path.with_name(path.stem+'_detail.npz')) as right:
            for name in ('frames','cars','bad','risk_leader'):assert np.array_equal(left[name],right[name])
            f,i=right['frames'],right['cars']
            d0,d=left['drac'],right['drac']
            t0,t=left['ttc'],right['ttc']
            assert np.isfinite(d).all() and np.isfinite(d0).all()
            assert np.array_equal(d0>3.4,d>3.4)
            assert np.array_equal(d0>=9,d>=9)
            for tau in (1.,1.5,2.):
                assert np.array_equal(t0<tau,t<tau)
                assert np.array_equal(left['ttc_same']<tau,right['ttc_same']<tau)
                assert abs((t<tau).sum()*DT-met.loc[(a,s),f'tet_{tau:g}'])<1.e-9
            with np.load(path.with_name(path.stem+'_decisions.npz')) as q:
                x,v=q['x64'],q['v64']
                mask=zone_mask(x,x[400,0],15000)
                mask[:401]=False;mask[:,0]=False
                assert np.array_equal(np.flatnonzero(mask),f.astype(int)*709+i)
                lead=right['risk_leader']
                gap=(x[f,lead]-x[f,i])%15000-5
                dv=v[f,i]-v[f,lead]
                rebuilt=np.divide(dv**2,2*gap,out=np.zeros_like(gap),where=(dv>0)&(gap>0))
                assert np.allclose(rebuilt,d,rtol=0,atol=1.e-8)
                error=abs(edi_excess(rebuilt).sum()*DT-met.loc[(a,s),'edi'])
                assert error<1.e-7
                frame_sum=edi_excess(d).sum()*DT
                assert abs(frame_sum-met.loc[(a,s),'edi'])<1.e-8
                with np.load(path) as r:
                    assert np.array_equal(d.astype('f4'),r['drac'][f,i])
                    assert np.array_equal(x.astype('f4'),r['x'])
            with np.load(path) as rn,np.load(old) as ro:
                def full(r):return float(edi_excess(r['drac'][401:,1:].astype(float)).sum()*DT)
                whole=full(rn)-full(ro)
                totaldiff=np.abs(rn['x'][f,i]-ro['x'][f,i])
                assert (rn['lane'][f,i]==ro['lane'][f,i]).all()
            checks.append(dict(arm=a,seed=s,zone_carframes=len(d),max_drac_diff=float(np.abs(d0-d).max()),
                max_capped_excess_diff=np.abs(edi_excess(d0)-edi_excess(d)).max(),max_tit2_diff=np.abs(np.maximum(2-t0,0)-np.maximum(2-t,0)).max(),
                max_rebuild_edi_error=error,max_in_zone_position_diff_m=totaldiff.max(),outside_and_inside_edi_change_f32=whole))
    print(pd.DataFrame(checks).to_string(index=False))
    pd.DataFrame(checks).to_csv(OUT/'independent_risk.csv',index=False)
    x=met.edi.unstack('arm').sort_index()
    diff=table('differences').query("metric=='edi'").set_index('seed').sort_index()
    assert x.index.equals(diff.index) and x.shape==(20,10) and not x.isna().any().any()
    for b,l in [('B1','L1'),('B2','L1'),('B1','L2'),('B1','L3')]:
        assert np.allclose(x[b+l]-x[b]-(x[l]-x.A0),diff['I_'+b+l],rtol=0,atol=1.e-9)
    for name,z in [('L2-L3',x.L2-x.L3),('B1L2-B1L3',x.B1L2-x.B1L3),('I_ETA',x.B1L2-x.B1L3-(x.L2-x.L3))]:
        assert np.allclose(z,diff[name],atol=1.e-9,rtol=0)
    assert set(read(OUT/'samples.json')['clean'])==set(read(RAW/'samples.json')['clean'])
    delta=met.select_dtypes('number')-m0.select_dtypes('number')
    maxima={key:float(delta[key].abs().max()) for key in ['edi','edi_rate','uncapped','high_time','mean_drac','tet_1','tet_1.5','tet_2','tit_1','tit_1.5','tit_2','contact']}
    print(maxima)
    assert maxima['edi']<1e-8 and maxima['contact']==0
    scripts=list(Path(__file__).parent.glob('*origin*_008.py'))
    file_write(OUT/'final_checks.json',dict(verified=True,original=check(),git=subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),
        python=platform.python_version(),numpy=np.__version__,pandas=pd.__version__,reused=len(same),recomputed=6,requests=int(p.issued.sum()),
        started=int(p.started.sum()),expired=int(p.origin_expired.sum()),incentive_revoked=int(p.revoked.sum()),pending=int(p.pending.sum()),
        off_target=int(p.off_target.sum()),shifted_starts=int(moved.sum()),new_starts=int((p.started.sum()-p0.started.sum())+p.origin_expired.sum()),
        waits_over_20=int((p.wait_s>20).sum()),contacts=len(contact_set(OUT)),maxima=maxima,
        scripts={q.name:hashfile(q) for q in scripts},
        artifacts={q.name:hashfile(q) for q in OUT.iterdir() if q.is_file() and q.name!='final_checks.json'}))
if __name__=='__main__':main()
