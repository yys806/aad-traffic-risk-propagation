"""Paired highD longitudinal replay for Y5.2.2. Run select, pilot, then eval."""
import argparse
import json
import zipfile

import numpy as np
import pandas as pd

from departure_004 import BASE, FILES, PILOT, digest
from hdm_departure_005 import OUT
import hdm_core_v3 as h

OUT = OUT / 'highd_replay'
TP = 1.
DT = .05
R = 25
M = 60
GRID = np.arange(-M, 41)*DT
START = 731005
NOISE = 32


def write(name, data):
    (OUT / name).write_text(json.dumps(data, indent=2), encoding='utf-8')


def select(pairs):
    pool = pairs[['loc','rec']].drop_duplicates().sort_values(['loc','rec'])
    rng = np.random.default_rng(START)
    dev = {r for ds, r in PILOT if ds == 'highD'}
    return dict(seed=START, pilot=[1,12], budget='Two random non-development recordings per eligible site, or all if fewer than two',
                design='All 0.0.4 matched 2 s target groups in chosen recordings. Fixed seed. No model outcomes used.',
                development_recordings=sorted(dev),
                evaluation={int(loc): sorted(map(int,rng.choice(r.rec, min(2,len(r)), replace=False)))
                            for loc,r in pool[~pool.rec.isin(dev)].groupby('loc')},
                skipped_locations=sorted(set(map(int,pool['loc']))-set(map(int,pool[~pool.rec.isin(dev)]['loc']))))


def drive(x, v, a, leader, rng=None, alternative=False):
    """Current leader ID with delayed kinematics, as in car_accels_multilane."""
    x, v, a = x.copy(), v.copy(), a.copy()
    e, sq = np.exp(-DT/h.P.taur), np.sqrt(2*DT/h.P.taur)
    ws, wv = (rng.standard_normal(2) if rng is not None else (0.,0.))
    for k in range(M,M+40):
        kd = k-round(TP/DT)
        if alternative:
            lane = np.ones(3, dtype=int)
            lane[[0,leader]] = 0
            lane_index = h.build_lane_index(x[k],lane,n_lanes=2)
            raw = h.car_accels_multilane(k,x,v,a,3,1,np.repeat(TP,3),DT,False,
                    np.zeros(3),np.zeros(3),None,e,sq,np.repeat(h.P.bmax,3),
                    lane_index,fixed_vehicles=(1,2))[0]
        else:
            if rng is not None:
                ws, wv = e*np.array([ws,wv])+sq*rng.standard_normal(2)
            raw = h._hdm_accel_for_leaders(0,[leader],kd,kd-1,0.,x[kd,0],v[kd,0],a[kd,0],
                            x,v,1,TP,rng is not None,ws,wv,h.P.bmax)
        a[k+1,0] = np.clip(raw,-h.P.bmax,h.P.a)
        v[k+1,0] = max(0.,v[k,0]+a[k+1,0]*DT)
        a[k+1,0] = (v[k+1,0]-v[k,0])/DT
        x[k+1,0] = x[k,0]+.5*(v[k,0]+v[k+1,0])*DT
    return x, v


def score(x,v,wide,time,lead):
    v0=v[0,0]
    gap=x[:,2]-x[:,0]-wide[1]
    dv = v[-1,0]-v0
    shrink=gap[0]-gap[-1]
    closing=v[0,0]-v[0,2]
    actual_gap=x[:,lead]-x[:,0]-wide[lead-1]
    actual_closing=np.maximum(0,v[:,0]-v[:,lead])
    return np.array([dv,float(dv>.5),float(abs(dv)<=.5),float(dv<-.5),
                     shrink,float(shrink>2),float(dv>.5 and shrink>2),shrink-2*closing,
                     float((2*actual_closing>actual_gap).any()),
                     float((actual_closing**2>6.8*actual_gap).any()),float((actual_gap<=0).any()),
                     np.trapezoid(v[:,0]-v[:,2],time)-shrink])


NAMES = ['dv','acc','steady','dec','shrink','fill','joint','drift','ttc2','drac34','overlap','integration_error']
KEY = ['veh','frame']


def load_raw(z,rec,ids):
    prefix=f'data/{rec:02d}_'
    meta=pd.read_csv(z.open(prefix+'tracksMeta.csv')).set_index('id')
    raw=pd.read_csv(z.open(prefix+'tracks.csv'),engine='pyarrow',
                   usecols=['id','frame','x','width','xVelocity','xAcceleration','precedingId','laneId'])
    raw=raw[raw.id.isin(ids)].copy()
    raw['sign']=2*raw.id.map(meta.drivingDirection)-3
    raw['x']=(raw.x+raw.width/2)*raw['sign']
    raw['v']=raw.xVelocity*raw['sign']
    raw['a']=raw.xAcceleration*raw['sign']
    return meta, {int(i):m.set_index('frame') for i,m in raw.groupby('id')}


def replay(r,tracks,meta,pilot):
    ids=[int(r.veh),int(r.old),int(r.new)]
    fk=int(r.frame)
    lead=2 if r.treat else 1
    if not meta.loc[ids,'class'].eq('Car').all():
        return 'not_three_cars', {}
    spans=[(fk-3*R,fk+2*R),(fk-3*R,fk if r.treat else fk+2*R),(fk-3*R,fk+2*R)]
    tr=[tracks[i].reindex(range(lo,hi+1)) for i,(lo,hi) in zip(ids,spans)]
    if any(q.v.isna().any() for q in tr):
        return 'short_raw', {}
    f,o,n=tr
    assert all(meta.loc[i,'drivingDirection']==meta.loc[ids[0],'drivingDirection'] for i in ids)
    assert f.precedingId.iloc[:75].eq(ids[1]).all()
    assert f.precedingId.iloc[75:].eq(ids[lead]).all() and f.laneId.nunique()==1
    assert o.precedingId.loc[fk-1]==ids[2]
    if not r.treat:
        assert o.precedingId.loc[fk:fk+2*R].eq(ids[2]).all()
    raw_time=np.arange(-75,51)/R
    xx, vv, aa=[np.column_stack([np.interp(GRID,raw_time[:len(q)],q[k]) for q in tr]) for k in ['x','v','a']]
    # The departing O is never a post-anchor input in that condition.
    xx -= xx[M,0]
    wid=np.array([(f.width.iloc[75]+q.width.iloc[75])/2 for q in [o,n]])
    # Raw geometry at native endpoints is separately verified against the 0.0.4 table.
    fx=np.full((51,3),np.nan); fv=fx.copy()
    for j,q in enumerate(tr):
        fx[:len(q)-75,j]=q.x.iloc[75:]
        fv[:len(q)-75,j]=q.v.iloc[75:]
    actual=score(fx,fv,wid,raw_time[75:],lead)
    gap_start=fx[0,2]-fx[0,0]-wid[1]
    assert abs(actual[0]-r.dv2)<1e-7 and abs(gap_start-r.newgap)<.04 and abs(actual[4]-r.shrink2)<.06
    # Retain exact 0.0.4 strict discrete thresholds, even for rounding-boundary ties.
    actual[1:4]=[r.dv2>.5,abs(r.dv2)<=.5,r.dv2<-.5]
    actual[[5,6]]=[r.shrink2>2,r.shrink2>2 and r.dv2>.5]
    # Change in F's displacement is exactly the paired change in N net-gap shrinkage.
    xx[:,1:] += h.P.L-wid
    xd,vd=drive(xx,vv,aa,lead)
    det=score(xd[M:],vd[M:],np.full(2,h.P.L),GRID[M:],lead)
    eq=0.
    if pilot:
        xd2,vd2=drive(xx,vv,aa,lead,alternative=True)
        eq=max(np.max(np.abs(xd-xd2)),np.max(np.abs(vd-vd2)))
        assert eq<1e-10
    scores=[]
    for j in range(NOISE):
        rng=np.random.default_rng([START,int(r.rec),ids[0],fk,j])
        xn,vn=drive(xx,vv,aa,lead,rng)
        scores.append(score(xn[M:],vn[M:],np.full(2,h.P.L),GRID[M:],lead))
    result={prefix+k:float(val) for prefix,row in [('real_',actual),('det_',det),('noise_',np.mean(scores,axis=0))]
            for k,val in zip(NAMES,row)}
    result.update(eq_error=float(eq),gap_error=float(gap_start-r.newgap),shrink_error=float(actual[4]-r.shrink2),
                  closing0=float(vv[M,0]-vv[M,2]),oldclose0=float(vv[M,0]-vv[M,1]),
                  oldgap0=float(xx[M,1]-xx[M,0]-h.P.L),startgap=float(gap_start),startv=float(vv[M,0]))
    assert abs(np.trapezoid(vd[M:,0],GRID[M:])-(xd[-1,0]-xd[M,0]))<1e-9
    return 'ok',result


def run(recs,pairs,pilot):
    stats=[]; used=[]
    with zipfile.ZipFile('dataset/'+FILES['highD']) as z:
        for rec in recs:
            pp=pairs[pairs.rec.eq(rec)].copy()
            if pilot:
                pp=pp[pp.group.isin(pp.group.unique()[:8])]
            t=pp[KEY]
            c=pp[['control_veh','cf']].set_axis(KEY,axis=1)
            lookup=pd.read_parquet(BASE/f'highD_{rec:02d}.parquet').set_index(KEY, verify_integrity=True)
            keys=pd.MultiIndex.from_frame(pd.concat([t,c]).drop_duplicates())
            d=lookup.loc[keys].reset_index()
            assert d.seen2.all() and d.stay2.all()
            meta,tracks=load_raw(z,rec,np.unique(d[['veh','new','old']].to_numpy()))
            for r in d.itertuples(index=False):
                status, out=replay(r,tracks,meta,pilot)
                stats.append(dict(rec=rec,loc=r.loc,veh=r.veh,frame=r.frame,treat=r.treat,status=status,
                                  **{k:getattr(r,k) for k in ['v','a1','a2','a3','closing','newclose','released','oldgap','density']},
                                  **out))
            used.append(pp)
            print(rec, len(t.drop_duplicates()),len(c.drop_duplicates()),flush=True)
    return pd.DataFrame(stats), pd.concat(used,ignore_index=True)


def main():
    p=argparse.ArgumentParser()
    p.add_argument('stage', choices=['select','pilot','eval'])
    stage=p.parse_args().stage
    OUT.mkdir(parents=True,exist_ok=True)
    pairs=pd.read_parquet(BASE/'match/highD_target2.parquet')
    sampling=select(pairs)
    if stage=='select':
        write('sample.json',sampling)
        print(sampling)
        return
    assert json.loads((OUT/'sample.json').read_text())==json.loads(json.dumps(sampling))
    pilot=stage=='pilot'
    if not pilot:
        qc=json.loads((OUT/'pilot.json').read_text())
        assert qc['passed'] and qc['script']==digest(__file__) and qc['sample']==digest(OUT/'sample.json')
    recs=sampling['pilot'] if pilot else sorted(r for group in sampling['evaluation'].values() for r in group)
    rows, chosen=run(recs,pairs,pilot)
    ok=rows[rows.status.eq('ok')]
    assert len(ok) and ok.treat.nunique()==2
    rows.to_parquet(OUT/f'{stage}_events.parquet',index=False)
    chosen.to_parquet(OUT/f'{stage}_pairs.parquet',index=False)
    write(f'{stage}.json',dict(passed=True,script=digest(__file__),sample=digest(OUT/'sample.json'),
          kernel=digest(h.__file__),match=digest(BASE/'match/highD_target2.parquet'),
          recs=recs, rows=len(rows), used=len(ok), controls=int((~ok.treat).sum()),
          error={k:float(ok[k].abs().max()) for k in ['eq_error','gap_error','shrink_error','real_integration_error','det_integration_error']},
          config=dict(n_a=1,Tprime=TP,dt=DT,replicates=NOISE,**{k:getattr(h.P,k) for k in
                      ['v0','T','s0','a','b','bmax','L','taur','rc','Vs']})))


if __name__=='__main__':
    main()
