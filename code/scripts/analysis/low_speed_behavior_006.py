"""Reuse 0.0.4 observed risk sets and 0.0.5 highD three-car replay."""
import json
from pathlib import Path
import zipfile
import numpy as np
import pandas as pd

from departure_004 import BASE, FILES, PILOT
from match_departure_004 import calibrate
from match_hdm_005 import weighted_ks
from replay_highd_005 import load_raw, drive, score, NAMES, DT, GRID, M, h
from run_behavior_006 import OUT, file_write

F=('v','a1','a2','a3','closing','newclose','loggap','logrelease','density')
K=['rec','veh','frame']
MODES=('low','dense','low_dense')
LABELS={'human':'human','center':'switch_at_center','clearance':'switch_0.80s','completion':'switch_1.50s'}


def stratum(v,d,label):
    return (v<15.) if label=='low' else (d>=6) if label=='dense' else (v<15.)&(d>=6)


def stat_names(dv,shrink):
    return dict(acc=(dv>.5).astype(float),hold=(np.abs(dv)<=.5).astype(float),dec=(dv<-.5).astype(float),
                fill=(shrink>2.).astype(float),joint=((dv>.5)&(shrink>2.)).astype(float),dv=dv,shrink=shrink)


def contrast(x,w,rec):
    x,w=np.asarray(x,float),np.asarray(w,float)
    rr,b=np.unique(rec,return_inverse=True)
    m=len(rr)
    avg=np.average(x,weights=w)
    if m<2:
        return avg,np.nan,np.nan,m
    num=np.bincount(b,weights=w*x)
    den=np.bincount(b,weights=w)
    draws=np.random.default_rng(60326).multinomial(m,np.ones(m)/m,size=5000)
    boot=(draws@num)/(draws@den)
    lo,hi=np.quantile(boot,[.025,.975])
    return avg,lo,hi,m


def case_pairs(p,g):
    return p[stratum(p.tv,p.tdensity,g)&stratum(p.cv,p.cdensity,g)].copy()


def weight_support(p):
    t=p.groupby('group').w.sum()
    c=p.groupby(['rec','control_veh','cf']).w.sum()
    r=p.groupby('rec').w.sum()
    return dict(treated_ess=float(t.sum()**2/(t@t)),control_ess=float(c.sum()**2/(c@c)),
                max_recording_weight=float(r.max()/r.sum()))


def calibrate_pairs(p):
    p=p.sort_values('group').reset_index(drop=True)
    g=p.group.ne(p.group.shift()).cumsum().to_numpy()-1
    t,c=[pd.DataFrame({key:(np.log(p[a+orig]) if key.startswith('log') else p[a+orig])
          for key,orig in zip(F,('v','a1','a2','a3','closing','newclose','oldgap','released','density'))})
          for a in ['t','c']]
    feats=list(F)
    for var,cuts in {'a1':[-.2,0.,.2],'closing':[-1.,0.,1.],'newclose':[-1.,0.,1.]}.items():
        for q in cuts:
            col=f'{var}<{q}'
            for d in [t,c]:
                d[col]=(d[var]<q).astype(float)
            feats.append(col)
    if len(p)==1:
        w=w0=np.ones(1)
    else:
        w,w0=calibrate(t,c,p.distance.to_numpy(),g,feats)
    p=p.assign(w=w,base_weight=w0)
    balance=[]
    for k in F:
        a,b=t[k].to_numpy(),c[k].to_numpy()
        a0,b0=np.average(a,weights=w),np.average(b,weights=w)
        sd=np.sqrt((np.average((a-a0)**2,weights=w)+np.average((b-b0)**2,weights=w))/2)
        balance.append(dict(key=k,smd=(a0-b0)/sd if sd else np.nan,ks=weighted_ks(a,b,w)))
    return p,balance


def observed():
    raw=[]; result=[]; diag=[]
    for ds in ['highD','exiD']:
        dep=pd.read_csv(BASE/'departures.csv').query('ds==@ds')
        for mode,elig in [('speed','stay2'),('target','seen2')]:
            pairs=pd.read_parquet(BASE/'match'/f'{ds}_{mode}2.parquet')
            for g in MODES:
                d=dep[dep[elig]&stratum(dep.v,dep.density,g)]
                for key,m in stat_names(d.dv2,d.shrink2).items():
                    if mode=='speed' and key in ['fill','joint','shrink']:
                        continue
                    if not len(d):
                        continue
                    avg,lo,hi,recs=contrast(m,np.ones(len(d)),d.rec)
                    raw.append(dict(ds=ds,mode=mode,stratum=g,key=key,n=len(d),rec=recs,loc=d['loc'].nunique(),value=avg,lo=lo,hi=hi))
                if mode=='speed':
                    continue  # Raw speed is shared, matched analysis focuses on the same new target.
                p=case_pairs(pairs,g)
                if not len(p):
                    continue
                p,bal=calibrate_pairs(p)
                support=weight_support(p)
                diag.extend([dict(ds=ds,stratum=g,**r) for r in bal])
                t,c=[stat_names(p[a+'dv'],p[a+'shrink']) for a in ['t','c']]
                for key in t:
                    a,b=t[key],c[key]
                    avg,lo,hi,recs=contrast(a-b,p.w,p.rec)
                    result.append(dict(ds=ds,stratum=g,key=key,n=p.group.nunique(),rec=recs,**support,
                                       loc=p['loc'].nunique(),n_controls=p[['rec','control_veh','cf']].drop_duplicates().shape[0],
                                       treated=np.average(a,weights=p.w),control=np.average(b,weights=p.w),
                                       value=avg,lo=lo,hi=hi))
    for filename, rows in [('observed_strata',raw),('observed_control',result),('observed_balance',diag)]:
        pd.DataFrame(rows).to_csv(OUT/f'{filename}.csv',index=False)


def select(p):
    dev={r for ds,r in PILOT if ds=='highD'}
    p=p[~p.rec.isin(dev)].copy()
    ok=[np.asarray(stratum(p.tv,p.tdensity,k)&stratum(p.cv,p.cdensity,k)) for k in ['low','dense']]
    p=p[np.logical_or(*ok)].copy()
    valid=[]
    rng=np.random.default_rng(60726)
    for _,q in p.groupby('loc'):
        # Include every low-speed event with a same-stratum control.
        lo=sorted(q.loc[q.tv.lt(15)&q.cv.lt(15),'group'].unique())
        rest=sorted(q.loc[~q.group.isin(lo),'group'].unique())
        # Budget anchors in the dense-only support without looking at response.
        n=min(len(rest),30)
        if n:
            lo+=list(rng.choice(rest,n,replace=False))
        valid+=lo
    res=p[p.group.isin(valid)].sort_values(['group','distance','control_veh','cf'])
    # Vanishing weights from previous fit must not determine which trajectories are replayed.
    return res.groupby('group',sort=False).head(4).reset_index(drop=True)


def evolve(x,v,a,switch,innov,tau=1.,budget=32):
    """Vectorize the existing one-leader kernel across fixed-noise replications."""
    vout=np.broadcast_to(v[:,0],(budget,len(v))).copy()
    aout=np.broadcast_to(a[:,0],(budget,len(v))).copy()
    xout=np.broadcast_to(x[:,0],(budget,len(v))).copy()
    e, sq=np.exp(-DT/h.P.taur),np.sqrt(2*DT/h.P.taur)
    noise=innov is not None
    if noise:
        ws,wv=innov[0].T
    for k in range(M,M+40):
        lead=2 if k-M>=switch else 1
        kd=k-round(tau/DT)
        vi,ai=vout[:,kd],aout[:,kd]
        s=np.maximum(x[kd,lead]-xout[:,kd]-h.P.L,.2)
        dv=vi-v[kd,lead]
        if noise:
            ws,wv=e*ws+sq*innov[k-M+1,:,0],e*wv+sq*innov[k-M+1,:,1]
            sest=s*np.exp(h.P.Vs*ws)
            dv+=s*h.P.rc*wv
        else:
            sest=s
        spr=np.maximum(sest-tau*dv,.1)
        vpr=vi+tau*ai
        afree=h.P.a*(1-(np.maximum(vpr,0.)/h.P.v0)**4)
        afree_idm=h.P.a*(1-(vpr/h.P.v0)**4)
        target=np.maximum(h.P.s0+vpr*h.P.T+vpr*dv/(2*np.sqrt(h.P.a*h.P.b)),0.)
        aint=(afree_idm-h.P.a*(target/np.maximum(spr,1e-3))**2)-afree
        acc=np.clip(afree+np.maximum(aint,-(h.P.bmax+afree)),-h.P.bmax,h.P.a)
        vout[:,k+1]=np.maximum(0.,vout[:,k]+acc*DT)
        aout[:,k+1]=(vout[:,k+1]-vout[:,k])/DT
        xout[:,k+1]=xout[:,k]+.5*(vout[:,k]+vout[:,k+1])*DT
    return xout,vout


def lookup_motion(r, tracks, meta):
    ids=[r.veh,r.old,r.new]
    if not meta.loc[ids,'class'].eq('Car').all():
        return 'type',None
    fk=int(r.frame)
    f,o,n=(tracks[i].reindex(range(fk-75,fk+51)) for i in ids)
    if any(q.v.isna().any() for q in (f,n)) or o.v.iloc[:76].isna().any():
        return 'history_or_window',None
    if not r.treat and o.v.isna().any():
        return 'history_or_window',None
    assert f.precedingId.iloc[:75].eq(r.old).all()
    assert f.precedingId.iloc[75:].eq(r.new if r.treat else r.old).all()
    assert o.precedingId.loc[fk-1]==r.new
    tr=[f,o,n]
    native=np.arange(-75,51)/25
    x,v,a=[np.column_stack([np.interp(GRID,native[q[k].notna()],q[k].dropna()) for q in tr]) for k in ['x','v','a']]
    width=[(f.width.loc[fk]+q.width.loc[fk])/2 for q in tr[1:]]
    check=score(np.column_stack([q.x.loc[fk:] for q in tr]),np.column_stack([q.v.loc[fk:] for q in tr]),width,native[75:],2 if r.treat else 1)
    assert abs(check[0]-r.dv2)<1e-7 and abs(check[4]-r.shrink2)<.061
    # Delayed-kicker uses O at time k-1 s; hold until 1.5 s needs O through about +0.45 s.
    if r.treat and o.v.loc[fk:fk+13].isna().any():
        return 'departed_track_too_short',None
    x-=x[M,0]
    x[:,1:]+=h.P.L-np.array(width)
    inn=np.random.default_rng([60626,r.rec,r.veh,r.frame]).standard_normal((41,32,2))
    scores={}
    endgap=x[M,2]-x[M,0]-h.P.L
    def score_pair(xs,vs):
        dv=vs[:,-1]-vs[:,M]
        shrink=endgap-(x[-1,2]-xs[:,-1]-h.P.L)
        w=stat_names(dv,shrink)
        return {key:float(z.mean()) for key,z in w.items()}
    was=stat_names(np.array([r.dv2]),np.array([r.shrink2]))
    scores['human']={key:float(value[0]) for key,value in was.items()}
    error=0.
    if not r.treat:
        splits={'center':41,'clearance':41,'completion':41}
    else:
        splits={'center':0,'clearance':16,'completion':30}
    for j,(name,switch) in enumerate(splits.items()):
        if j and not r.treat:
            scores[name]=scores['center']
            continue
        xd,vd=evolve(x,v,a,switch,None,budget=1)
        if j==0:
            x0,v0=drive(x,v,a,2 if r.treat else 1)
            error=float(max(np.max(np.abs(xd[0]-x0[:,0])),np.max(np.abs(vd[0]-v0[:,0]))))
            assert error<1e-9, error
        xn,vn=evolve(x,v,a,switch,inn)
        scores[name]=score_pair(xn,vn)
        scores['det_'+name]=score_pair(xd,vd)
    return 'ok',(scores,error)


def replay():
    pairs=select(pd.read_parquet(BASE/'match/highD_target2.parquet'))
    pairs.to_parquet(OUT/'real_replay_selection.parquet',index=False)
    stats=[]; flow=[]
    with zipfile.ZipFile('dataset/'+FILES['highD']) as z:
        for rec,pp in pairs.groupby('rec'):
            lookup=pd.read_parquet(BASE/f'highD_{rec:02d}.parquet').set_index(['veh','frame'],verify_integrity=True)
            combo=pd.concat([pp[['veh','frame']],pp[['control_veh','cf']].set_axis(['veh','frame'],axis=1)]).drop_duplicates()
            d=lookup.loc[pd.MultiIndex.from_frame(combo)].reset_index()
            meta,tracks=load_raw(z,rec,np.unique(d[['veh','old','new']]))
            for r in d.itertuples(index=False):
                status,out=lookup_motion(r,tracks,meta)
                row=dict(rec=int(rec),veh=r.veh,frame=r.frame,loc=r.loc,treat=r.treat,status=status,
                         v=r.v,density=r.density)
                flow.append(row)
                if status=='ok':
                    ss,err=out
                    row=dict(**row,error=err)
                    for k,z0 in ss.items():
                        row.update({f'{k}_{key}':a for key,a in z0.items()})
                    if not r.treat:
                        for key in ss['det_center']:
                            row['det_clearance_'+key]=row['det_center_'+key]
                            row['det_completion_'+key]=row['det_center_'+key]
                    stats.append(row)
            print('real replay rec',rec,len(d),flush=True)
    pd.DataFrame(flow).to_csv(OUT/'real_replay_flow.csv',index=False)
    pd.DataFrame(stats).to_parquet(OUT/'real_replay_events.parquet',index=False)
    summarize_replay()


def summarize_replay():
    data=pd.read_parquet(OUT/'real_replay_events.parquet')
    lookup=data.set_index(K,verify_integrity=True)
    p0=pd.read_parquet(OUT/'real_replay_selection.parquet')
    rows=[]; cd=[]; diag=[]
    for g in MODES:
        ev=data[data.treat&stratum(data.v,data.density,g)]
        for name in list(LABELS)[1:]+['det_center','det_clearance','det_completion']:
            for key in stat_names(np.array([]),np.array([])):
                if not len(ev):
                    continue
                a,b=ev[name+'_'+key],ev['human_'+key]
                val,lo,hi,n=contrast(a-b,np.ones(len(ev)),ev.rec)
                rows.append(dict(stratum=g,case=name,key=key,n=len(ev),rec=n,loc=ev['loc'].nunique(),
                                 human=b.mean(),model=a.mean(),value=val,lo=lo,hi=hi))
        p=case_pairs(p0,g)
        ti=pd.MultiIndex.from_frame(p[K])
        ci=pd.MultiIndex.from_frame(p[['rec','control_veh','cf']].set_axis(K,axis=1))
        p=p[ti.isin(lookup.index)&ci.isin(lookup.index)]
        if not len(p): continue
        p,bal=calibrate_pairs(p)
        support=weight_support(p)
        diag.extend([dict(stratum=g,**r) for r in bal])
        t=lookup.loc[pd.MultiIndex.from_frame(p[K])].reset_index(drop=True)
        c=lookup.loc[pd.MultiIndex.from_frame(p[['rec','control_veh','cf']].set_axis(K,axis=1))].reset_index(drop=True)
        assert t.treat.all() and (~c.treat).all()
        for name in list(LABELS)[1:]:
            for key in stat_names(np.array([]),np.array([])):
                a=t[name+'_'+key]-c[name+'_'+key]
                b=t['human_'+key]-c['human_'+key]
                val,lo,hi,n=contrast(a-b,p.w,p.rec)
                cd.append(dict(stratum=g,case=name,key=key,treated_n=p.group.nunique(),rec=n,**support,
                               control_n=p[['rec','control_veh','cf']].drop_duplicates().shape[0],
                               human=np.average(b,weights=p.w),model=np.average(a,weights=p.w),value=val,lo=lo,hi=hi))
    for name,tab in [('real_replay_paired',rows),('real_replay_matched',cd),('real_replay_balance',diag)]:
        pd.DataFrame(tab).to_csv(OUT/f'{name}.csv',index=False)


if __name__=='__main__':
    OUT.mkdir(parents=True,exist_ok=True)
    observed()
    replay()
