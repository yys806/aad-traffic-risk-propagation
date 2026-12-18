"""Same-run HDM comparisons and common support between HDM and real events."""
import argparse
import json

import numpy as np
import pandas as pd
from scipy.spatial import cKDTree

from departure_004 import BASE as REAL, digest
from hdm_departure_005 import OUT, RATE, L, load_run, center_lanes, event_frames, verify_rows
from match_departure_004 import calibrate


# Card widths are in physical units. Log-gap calipers use the 0.0.4 scale.
FEATURES = dict(v=3., loggap=.48, closing=2., a1=.40, a2=.55, a3=.65, density=3.,
                newclose=1.5, logrelease=.62)
CUTS = dict(a1=(-.2, 0, .2), closing=(-2,-1,0,1,2), newclose=(-2,-1,-.5,0,.5,1,2,3))
TIGHT = dict(v=1.0, loggap=.23, closing=.85, a1=.18, a2=.30, a3=.40, density=2., newclose=.65, logrelease=.32)
SHAPE = {**CUTS, 'a1':(-.3,-.2,-.1,-.05,0,.05,.1,.2,.3), 'a2':(-.2,-.1,0,.1,.2),
         'v':(15,20,23,25,26,27,27.5,28,28.25,28.5,28.75,29,30,32,35),
         'loggap':tuple(np.log([15,25,35,45,55,65,70,75,80,90,105,130])),
         'logrelease':tuple(np.log([15,25,40,60,75,90,110,130,160,200])),
         'density':(1,2,3,4,5,6,7,8)}
ARMS = ('A0_natural','V2A1_natural','V2A1_message')
IDS = ['rec','veh','frame']


def prepare(d):
    d = d.reset_index(drop=True).copy()
    d['loggap'] = np.log(d.oldgap)
    d['logrelease'] = np.log(d.released)
    for key, cuts in SHAPE.items():
        for cut in cuts:
            d[f'{key}<{cut}'] = (d[key]<cut).astype(float)
    return d


def eligible(data, mode, control=False):
    if mode == 'target':
        return data[data.seen2]
    if mode == 'speed':
        return data[data.stay2 & (data.intact2 if control else True)]
    raise ValueError(mode)


def weighted_ks(a,b,w):
    knots=np.unique(np.r_[a,b])
    def cdf(values):
        order=np.argsort(values)
        weights=np.r_[0,np.cumsum(w[order])/w.sum()]
        return weights[np.searchsorted(values[order],knots,side='right')]
    return float(np.max(np.abs(cdf(a)-cdf(b))))


def collect(t,c,within=False, cap=16, calipers=FEATURES):
    """Caliper pairs. In a run exclude members of the original triplet."""
    d=[]; ti=[]; ci=[]
    features=list(calipers)
    scale=np.array(list(calipers.values()))
    tv=t[features].to_numpy(float)/scale
    cv=c[features].to_numpy(float)/scale
    if not len(t) or not len(c):
        return np.array(ti,int),np.array(ci,int),np.array(d,float)
    assert np.isfinite(tv).all() and np.isfinite(cv).all()
    tree=cKDTree(cv)
    options=tree.query_ball_point(tv,1+1e-9,p=np.inf)
    cwho=c[['veh','old','new']].to_numpy()
    twho=t[['veh','old','new']].to_numpy()
    if within:
        ct, cx, cl = [c[k].to_numpy() for k in ['frame','x','lane']]
        tt, tx, tl = [t[k].to_numpy() for k in ['frame','x','lane']]
    vkey=c.rec.to_numpy(dtype=np.int64)*10**7+c.veh.to_numpy(dtype=np.int64)
    for i, opts in enumerate(options):
        if not opts:
            continue
        j=np.asarray(opts,int)
        dist=((cv[j]-tv[i])**2).sum(axis=1)
        if within:
            time=np.abs(ct[j]-tt[i])/(300*RATE)
            dx=np.abs(cx[j]-tx[i]); space=np.minimum(dx,L-dx)/105
            same_vehicle=np.isin(cwho[j],twho[i]).any(axis=1)
            keep=(time<=1)&(space<=1)&(cl[j]==tl[i])&~same_vehicle
            j,dist=j[keep],(dist+time**2+space**2)[keep]
        order=np.lexsort((j,dist))
        j,dist=j[order],dist[order]
        _, pos=np.unique(vkey[j],return_index=True)
        keep=np.sort(pos)[:cap]
        ti.extend(np.repeat(i,len(keep))); ci.extend(j[keep]); d.extend(dist[keep])
    return np.asarray(ti,int),np.asarray(ci,int),np.asarray(d,float)


def compare_pairs(a,b,distance,groups,extra=()):
    # The held-out third second is screened by a caliper and reported in diagnostics.
    before=[k for k in FEATURES if k!='a3']
    cut_cols=[f'{key}<{cut}' for key,cuts in SHAPE.items() for cut in cuts]
    w0,_=calibrate(a,b,distance,groups,before+list(extra))
    w,base=calibrate(a,b,distance,groups,before+cut_cols+list(extra))
    return base,w0,w


def balance(a,b,weights):
    data=[]
    for column in FEATURES:
        aa,bb=a[column].to_numpy(float), b[column].to_numpy(float)
        for method,weight in weights.items():
            mu,nu=np.average(aa,weights=weight),np.average(bb,weights=weight)
            pooled=np.sqrt(np.average(((aa-mu)**2+(bb-nu)**2)/2,weights=weight))
            smd=(mu-nu)/max(pooled,1e-8)
            data.append(dict(var=column,method=method,t=mu,c=nu,smd=smd,ks=weighted_ks(aa,bb,weight)))
    return data


def weights_and_rows(t,c,ti,ci,distance):
    a,b=t.iloc[ti].reset_index(drop=True),c.iloc[ci].reset_index(drop=True)
    g=np.searchsorted(np.unique(ti),ti)
    base,mean,shape=compare_pairs(a,b,distance,g)
    assert np.isfinite(shape).all() and np.isclose(shape.sum(),len(np.unique(ti)))
    assert np.max(shape/base)<5.01
    weights=dict(base=base,mean=mean,shape=shape)
    return a,b,g,weights


def pair_table(a,b,g,w,distance):
    tbl=pd.DataFrame(dict(group=g,distance=distance,**w))
    for prefix,d in [('t_',a),('c_',b)]:
        fields=IDS+list(FEATURES)+['old','new','dv2','shrink2','released','loc']
        for col in fields:
            tbl[prefix+col]=d[col]
    assert not tbl.duplicated(['group','c_rec','c_veh']).any()
    return tbl


def within(events, mode, category):
    arm,origin=category.split('_',1)
    t=prepare(eligible(events[(events.arm==arm)&(events.origin==origin)&~events.direct], mode))
    es=[]; cs=[]; dist=[]
    for rec,g in t.groupby('rec'):
        c=eligible(pd.read_parquet(OUT/'runs'/f'{arm}_{rec}_controls.parquet'),mode,control=True)
        c=prepare(c.assign(loc=rec))
        i,j,dd=collect(g,c,within=True)
        if len(i):
            es.append(g.iloc[i]); cs.append(c.iloc[j]); dist.extend(dd)
    if not es:
        return None,[],len(t)
    a=pd.concat(es).sort_index(kind='stable')
    b=pd.concat(cs)
    idx=np.argsort(pd.concat(es).index,kind='stable')
    b=b.iloc[idx].reset_index(drop=True)
    dist=np.asarray(dist)[idx]
    g=np.searchsorted(np.unique(a.index),a.index)
    a=a.reset_index(drop=True)
    assert ((a.rec==b.rec)&(a.lane==b.lane)).all()
    assert not np.any((a[['veh','old','new']].to_numpy()[:,:,None]==b[['veh','old','new']].to_numpy()[:,None,:]))
    ww=compare_pairs(a,b,dist,g)
    w=dict(zip(['base','mean','shape'],ww))
    tbl=pair_table(a,b,g,w,dist)
    return tbl,[dict(category=category,mode=mode,**r) for r in balance(a,b,w)],len(t)


def cross(events, real, mode, category, ds, exclude_location=None, tight=False):
    arm, origin=category.split('_',1)
    t=prepare(eligible(events[(events.arm==arm)&(events.origin==origin)&~events.direct],mode))
    c=real[(real.ds==ds)&real.has&(real.kind==1)&(real.okind==1)]
    if exclude_location is not None:
        c=c[c['loc']!=exclude_location]
    c=prepare(eligible(c,mode))
    i,j,d=collect(t,c,cap=24,calipers=TIGHT if tight else FEATURES)
    if not len(i):
        return None,[],len(t),len(c)
    a,b,g,w=weights_and_rows(t,c,i,j,d)
    tbl=pair_table(a,b,g,w,d)
    return tbl,[dict(category=category,mode=mode,ds=ds,tight=tight,**r) for r in balance(a,b,w)],len(t),len(c)


def verify_control_pairs(tbl, arm):
    x,v,lane,events,_,*_=load_run(arm,240)
    center,_,_=center_lanes(lane,events,event_frames(events,lane))
    pool=pd.read_parquet(OUT/'runs'/f'{arm}_240_controls.parquet')
    keys=tbl[['c_veh','c_frame']].drop_duplicates().rename(columns={'c_veh':'veh','c_frame':'frame'})
    raw=keys.merge(pool,on=['veh','frame'],how='left',validate='one_to_one',indicator=True)
    assert raw['_merge'].eq('both').all()
    assert np.all(raw['has'])
    errors=verify_rows(raw, x, v, center)
    assert errors < .008
    return len(raw),errors


def main():
    cli=argparse.ArgumentParser()
    cli.add_argument('phase',choices=['pilot','batch'])
    args=cli.parse_args()
    pilot=args.phase=='pilot'
    seeds=[240] if pilot else range(240,260)
    folder=OUT/('pilot_match' if pilot else 'match')
    folder.mkdir(exist_ok=True)
    sim=pd.concat([pd.read_parquet(OUT/'runs'/f'{arm}_{seed}_events.parquet')
                   for arm in ['A0','V2A1'] for seed in seeds],ignore_index=True)
    sim['loc']=sim.rec
    real=pd.read_csv(REAL/'departures.csv')
    within_diag=[]; cross_diag=[]; inventory=[]; verified=[]
    for cat in ARMS:
        for mode in ['speed','target']:
            tbl,diag,n=within(sim,mode,cat)
            within_diag.extend(diag)
            if tbl is not None:
                tbl.to_parquet(folder/f'within_{cat}_{mode}.parquet',index=False)
                if pilot and mode=='target':
                    m,err=verify_control_pairs(tbl,cat.split('_',1)[0])
                    verified.append(dict(category=cat,controls=m,error=err))
            inventory.append(dict(kind='within',ds='HDM',category=cat,mode=mode,available=n,
                                  matched=tbl.group.nunique() if tbl is not None else 0))
            for ds in ['highD','exiD'] if not pilot else ['highD']:
                for tight in (False,True):
                    tbl,diag,nt,nc=cross(sim,real,mode,cat,ds,tight=tight)
                    cross_diag.extend(diag)
                    if tbl is not None:
                        tbl.to_parquet(folder/f'cross_{ds}_{cat}_{mode}{"_tight" if tight else ""}.parquet',index=False)
                    inventory.append(dict(kind='cross',ds=ds,category=cat,mode=mode,available=nt,tight=tight,
                                          available_real=nc,matched=tbl.group.nunique() if tbl is not None else 0))
    pd.DataFrame(within_diag).to_csv(folder/'within_balance.csv',index=False)
    pd.DataFrame(cross_diag).to_csv(folder/'cross_balance.csv',index=False)
    coverage=pd.DataFrame(inventory)
    coverage.to_csv(folder/'coverage.csv',index=False)
    print(coverage.to_string(index=False),flush=True)
    if pilot:
        geometry=json.loads((OUT/'pilot_geometry.json').read_text())
        assert geometry['script']==digest('code/scripts/analysis/hdm_departure_005.py')
        assert len(verified)>=1 and all(x['controls']>0 for x in verified)
        # Empty tight-caliper support is a study result; the extraction gate
        # requires viable candidates under the wider declared comparison.
        wide=coverage[(coverage.ds=='highD')&(coverage.category=='A0_natural')&coverage.tight.eq(False)]
        assert len(wide)==2 and wide.matched.gt(0).all()
        assert coverage.query('category=="A0_natural" and kind=="within"').matched.gt(0).all()
        (OUT/'pilot_pass.json').write_text(json.dumps(dict(passed=True,script=geometry['script'],
            match_script=digest(__file__),verified=verified,coverage=inventory),indent=2),encoding='utf-8')


if __name__=='__main__':
    main()
