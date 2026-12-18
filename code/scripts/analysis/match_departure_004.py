"""Within-recording risk sets. Match on pre-switch states only."""
import numpy as np
import pandas as pd
import sys,json
from scipy.optimize import minimize
from departure_004 import BASE, PILOT, digest
from pathlib import Path

# physical tolerances, not safety thresholds
BASE_FEATURES={'v':3.,'loggap':.48,'closing':2.5,'a1':.56,'a2':.75,'density':3.,
               'x':105.,'y':105.,'frame':7500.,'acc0':.8,'old_acc':1.,'okind':1.}
N_FEATURES={'newclose':3.,'logrelease':.62}
SPECS=[(s,h) for s in ('speed','target') for h in [2,5,8]]+[('anchor',2),('strict',2),('strictN',2)]
def sets(d,mode,h):
    target=mode in ('target','strictN')
    ok=d['seen'+str(h)] if target else d['stay'+str(h)]
    if mode=='anchor':
        ok=d.full2
    elif not target:
        ok=ok & (d.treat|d['intact'+str(h)])
    if mode in ('strict','strictN'):
        ok=ok & d.stable_n & (d.geom_error.abs()<.5) & (~d.has|(d.chain_error.abs()<1))
    return ok.to_numpy()

def candidates(d):
    d=d.reset_index(drop=True)
    d['loggap']=np.log(d.oldgap)
    d['logrelease']=np.log(d.released)
    features=list(BASE_FEATURES)+list(N_FEATURES)
    scale=np.array(list(BASE_FEATURES.values())+list(N_FEATURES.values()))
    x=d[features].to_numpy(float)/scale
    lanes=d.lane.to_numpy()
    types=d.kind.to_numpy()
    has=d.has.to_numpy()
    who=d[['veh','old','new']].to_numpy()
    tr=d.treat.to_numpy()
    frame=d.frame.to_numpy()
    sets_ok={s:sets(d,*s) for s in SPECS}
    results={s:[] for s in SPECS}
    for _,inds in d.groupby(['lane','kind','has']).indices.items():
        controls=inds[~tr[inds]]
        if not len(controls): continue
        for i in inds[tr[inds]]:
            valid=[s for s in SPECS if sets_ok[s][i]]
            if not valid: continue
            cols=len(features) if has[i] else len(BASE_FEATURES)
            diff=np.abs(x[controls,:cols]-x[i,:cols])
            keep=np.max(diff,axis=1)<=1.0000001
            if not keep.any(): continue
            c=controls[keep]
            dist=(diff[keep]**2).sum(axis=1)
            # Exclude the same driver or shared members of the original triplet.
            keep=~np.isin(who[c],who[i][who[i]>=int(d.ds.iat[0]=='highD')]).any(axis=1)
            order=np.argsort(dist[keep])
            c,dist=c[keep][order],dist[keep][order]
            for spec in valid:
                j=np.where(sets_ok[spec][c])[0]
                if not len(j): continue
                # At most one anchor per control vehicle within each risk set.
                _,pos=np.unique(who[c[j],0],return_index=True)
                j=j[np.sort(pos)[:12]]
                results[spec].extend((i,c[t],dist[t]) for t in j)
    return d,results


def calibrate(t,c,dist,group,features):
    # Tilt entire pairs toward common support. Cap at five times the initial pair mass.
    from scipy.special import expit
    z=(c[features].to_numpy(float)-t[features].to_numpy(float))
    scale=t[features].std(ddof=0).to_numpy()
    z=z/np.where(scale>1e-7,scale,1)
    first=np.r_[0,np.flatnonzero(np.diff(group))+1]
    n=len(first)
    base=np.exp(-dist)
    base/=np.add.reduceat(base,first)[group]
    def objective(beta,weights=False):
        score=z@beta[:-1]+beta[-1]-np.log(4.)
        w=5*base*expit(score)
        if weights: return w*n/w.sum()
        return (5*(base@np.logaddexp(0,score))/n-beta[-1]+.0005*np.dot(beta[:-1],beta[:-1]),
                np.r_[z.T@w/n+.001*beta[:-1],w.sum()/n-1])
    opt=minimize(objective,np.zeros(z.shape[1]+1),jac=True,method='L-BFGS-B')
    assert opt.success, opt.message
    return objective(opt.x,True),base

def assemble(ds,blocks,mode,h,where):
    feat=list(BASE_FEATURES)
    if mode in ('target','strictN'): feat+=list(N_FEATURES)
    else: feat+=['has']
    feat+=['pre_gap_change']
    audit=feat+['a3']
    tc=[];dc=[];di=[];eligible=0; ctrl=[]
    for d,results in blocks:
        ok=sets(d,mode,h)
        eligible+=np.sum(ok&d.treat)
        ctrl.append(d.loc[ok&~d.treat,audit].astype(float))
        a=results[mode,h]
        if len(a):
            i,j,dist=zip(*a)
            tc.append(d.iloc[list(i)])
            dc.append(d.iloc[list(j)])
            di.extend(dist)
    if not tc: return
    t=pd.concat(tc,ignore_index=True)
    c=pd.concat(dc,ignore_index=True)
    raw=pd.concat(ctrl,ignore_index=True)
    group=(t[['rec','veh','frame']].ne(t[['rec','veh','frame']].shift()).any(axis=1).cumsum()-1).to_numpy()
    m=group[-1]+1
    w,w0=calibrate(t,c,np.array(di),group,feat)
    assert np.allclose(w.sum(),m) and np.allclose(np.bincount(group,weights=w0),1)
    assert ((t.rec==c.rec)&(t.lane==c.lane)&(t.kind==c.kind)&(t.has==c.has)&(t.veh!=c.veh)).all()
    tt=t.drop_duplicates(['rec','veh','frame'])
    sd=tt[audit].astype(float).std(ddof=0).replace(0,np.nan)
    ct=c[audit].astype(float)
    un=tt[audit].astype(float).mean()
    tm=t[audit].astype(float).mul(w,axis=0).sum()/m
    cm=ct.mul(w,axis=0).sum()/m
    nu=ct.mul(w0,axis=0).sum()/m
    diag=pd.DataFrame(dict(treat=tm,raw=raw.mean(),matched=cm,sd=sd,
                           smd_pre=(un-raw.mean())/sd,smd_nearest=(un-nu)/sd,smd=(tm-cm)/sd))
    key=ds+'_'+mode+str(h)
    diag.to_csv(where/(key+'_balance.csv'))
    save=pd.DataFrame(dict(group=group,rec=t.rec,loc=t['loc'],veh=t.veh,frame=t.frame,
                           control_veh=c.veh,cf=c.frame,weight=w,base=w0,distance=di))
    for col in ['dv','shrink','direct','stay','seen']:
        for arm,frame in [('t',t),('c',c)]:
            save[arm+col]=frame[col+str(h)]
    for arm,frame in [('t',t),('c',c)]:
        for col in ['a3','a2','a1','v','closing','newclose','oldgap','density','released','kind','has']:
            save[arm+col]=frame[col]
    save.to_parquet(where/(key+'.parquet'),index=False)
    ww=save.groupby(['rec','control_veh']).weight.sum()
    return dict(ds=ds,mode=mode,h=h,eligible=int(eligible),matched=int(m),controls=len(ww),
                ess=m*m/(ww@ww),treated_ess=m*m/(np.bincount(group,weights=w)**2).sum(),max_ctrl=ww.max()/m,pretrend=diag.loc['a3','smd'],
                smd=diag.loc[feat,'smd'].abs().max(),coverage=m/eligible)

if __name__=='__main__':
    pilot=sys.argv[1]=='pilot'
    folder=BASE/('test_match' if pilot else 'match')
    folder.mkdir(exist_ok=True)
    res=[]
    for ds in ['highD','exiD']:
        inputs=sorted(BASE.glob(ds+'_??.parquet'))
        if pilot:
            pilot_files={f'{s}_{r:02d}.parquet' for s,r in PILOT if s==ds}
            inputs=[p for p in inputs if p.name in pilot_files]
        assert len(inputs)==(6 if pilot else (60 if ds=='highD' else 93))
        blocks=[candidates(pd.read_parquet(p)) for p in inputs]
        for spec in SPECS:
            a=assemble(ds,blocks,*spec,folder)
            if a: res.append(a)
        del blocks
    df=pd.DataFrame(res)
    df.to_csv(folder/'balance.csv',index=False)
    print(df.round(3).to_string(index=False))
