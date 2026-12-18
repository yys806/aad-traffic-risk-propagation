"""Offline cut-out risk sets from highD and exiD. One row per anchor."""
from pathlib import Path
import os, sys, json, zipfile, hashlib
from concurrent.futures import ProcessPoolExecutor
import numpy as np
import pandas as pd
import pyarrow.csv as csv

BASE=Path('code/outputs/replay/0.0.4')
PILOT=[('highD',1),('exiD',0),('highD',2),('exiD',1),('highD',3),('exiD',2)]
PILOT += [('highD',12),('highD',25),('highD',39),('exiD',18),('exiD',42),('exiD',67)]
FILES={'highD':'highD-dataset-v1.0.zip','exiD':'exiD-dataset-v2.1.zip'}
RATE=25
def digest(f):
    return hashlib.sha256(Path(f).read_bytes()).hexdigest()

def run(job):
    ds,no=job
    high=ds=='highD'
    tag=f'{ds}_{no:02d}'
    name=f'data/{no:02d}_'
    with zipfile.ZipFile(Path('dataset')/FILES[ds]) as z:
        rec=pd.read_csv(z.open(name+'recordingMeta.csv')).iloc[0]
        assert rec.frameRate==RATE
        meta=pd.read_csv(z.open(name+'tracksMeta.csv'))
        cols=('frame id x width xVelocity xAcceleration precedingId followingId laneId dhw y height' if high else
              'frame trackId xCenter yCenter length lonVelocity lonAcceleration leadId rearId laneChange laneletId leadDHW heading').split()
        tab=csv.read_csv(z.open(name+'tracks.csv'),read_options=csv.ReadOptions(use_threads=False),
                         convert_options=csv.ConvertOptions(include_columns=cols,column_types={} if high else {'laneletId': 'string'}))
        crc=z.getinfo(name+'tracks.csv').CRC
    def col(n): return tab[n].to_numpy()
    fid='id' if high else 'trackId'
    id=col(fid).astype(int)
    f=col('frame').astype(int)
    assert (np.diff(id)>=0).all() and ((np.diff(id)!=0)|(np.diff(f)==1)).all()
    n=len(f)
    start=np.r_[0,np.flatnonzero(np.diff(id))+1]
    ends=np.r_[start[1:],n]-1
    meta=meta.set_index(fid).loc[id[start]]
    if not np.array_equal(meta.initialFrame,f[start]) or not np.array_equal(meta.finalFrame,f[ends]):
        assert not high and np.all(f[start]>=meta.initialFrame) and np.all(f[ends]<=meta.finalFrame)
    meta_trimmed=int(np.sum(meta.numFrames.to_numpy()!=ends-start+1))
    kind=meta['class'].str.lower()
    vehicle=np.zeros(id.max()+2,dtype=np.int8)
    vehicle[id[start]]=np.select([kind.isin(['car','van']),kind.isin(['truck','bus','truck_bus','truckbus','truck_with_trailer'])],[1,2],0)
    off=np.full(len(vehicle),-n*2,dtype=int)
    off[id[start]]=start-f[start]
    def at(other,frame):
        a=off[other]+frame
        b=np.clip(a,0,n-1)
        return np.where((a==b)&(id[b]==other),b,-1)
    g=col('dhw' if high else 'leadDHW')
    lead=col('precedingId' if high else 'leadId').astype(int)
    rear=col('followingId' if high else 'rearId').astype(int)
    empty=0 if high else -1
    length=col('width' if high else 'length')
    if high:
        direction=np.zeros(len(vehicle),int)
        direction[id[start]]=2*meta.drivingDirection-3
        sign=direction[id]
        v=sign*col('xVelocity')
        acc=sign*col('xAcceleration')
        lane=col('laneId')
        lc=np.r_[False,(np.diff(id)==0)&(np.diff(lane)!=0)]
        x=col('x')+length/2
        y=col('y')+col('height')/2
    else:
        v=col('lonVelocity')
        acc=col('lonAcceleration')
        lane=pd.to_numeric(pd.Series(col('laneletId')).str.split(';',n=1).str[0],errors='coerce').fillna(-1).to_numpy(dtype=int)
        lc=col('laneChange')==1
        x,y=col('xCenter'),col('yCenter')
        sign=np.ones(n)
    assert np.isfinite(v).all() and np.isfinite(acc).all()
    old=at(np.roll(lead,1),f)
    # Eligibility up to the last pre-switch observation, using no future conditions.
    change=np.r_[True,(np.diff(id)!=0)|(np.diff(lead)!=0)]|lc
    idx=np.arange(n)
    valid=(lead!=empty)&(g>0)&(v>=0)&(vehicle[id]>0)
    first=np.maximum.accumulate(np.where(change,idx,0))
    first=np.maximum(first,np.maximum.accumulate(np.where(~valid,idx+1,0)))
    history=np.r_[False,(idx[:-1]-first[:-1]>=74)&(id[1:]==id[:-1])]
    switch=lead!=np.roll(lead,1)
    exits=(old>=0)&lc[old]&switch&~lc
    exits[0]=False
    eligible=history&~lc&(old>=1)&(vehicle[id[old]]>0)&(rear[old-1]==id)&(lane>=0)
    # One untreated time per second per vehicle; no dependence on future behavior.
    pool=(~switch)&~lc[old]&((f+id)%25==0)
    k=np.flatnonzero(eligible&(exits|pool))
    o=old[k]
    nn=lead[o-1]
    treat=exits[k]
    # Require the old leader's own leader to become the new one; separate open road.
    qualified=(~treat)|(lead[k]==nn)
    if high:
        qualified &= (lane[k-1]==lane[o-1])&(~treat|(abs(lane[o]-lane[o-1])==1))
    new=at(nn,f[k])
    visible=(nn!=empty)&(new>=1)&(g[o-1]>0)&(vehicle[nn]>0)&~lc[new]
    chain=g[k-1]+length[o-1]+g[o-1]
    after=np.where(treat,g[k],g[k]+length[o]+g[o])
    # An open-ended switch is informative for speed only.
    valid_new=visible&(after>g[k-1])&(np.abs(after-chain)<3)&(treat|(lead[o]==nn))
    keep=qualified&((nn==empty)|valid_new)
    qc=dict(ds=ds,rec=no,loc=int(rec.locationId),n=n,tracks=len(start),crc=crc,meta_trimmed=meta_trimmed,
            changes=int(lc.sum()),switch_exit=int(exits.sum()),eligible_exit=int(treat.sum()),
            inconsistent=int((treat&~qualified).sum()),invalid_n=int((treat&qualified&~keep).sum()),
            classes=kind.value_counts().to_dict(),script=digest(__file__))
    k,o,nn,treat,new,visible,chain,after=[a[keep] for a in (k,o,nn,treat,new,visible,chain,after)]
    b=k-1
    oldgap=g[b]
    # Same-frame local traffic count within 50 m in a travel direction.
    from scipy.spatial import cKDTree
    bearing=np.radians(col('heading')) if not high else np.where(sign<0,np.pi,0.)
    tree=cKDTree(np.column_stack((f*150.,x,y)),balanced_tree=False)
    near=tree.query_ball_point(np.column_stack((f[b]*150.,x[b],y[b])),50.)
    dens=np.array([np.count_nonzero(np.cos(bearing[u]-bearing[r])>0)-1 for r,u in zip(b,near)])
    del tree,near
    gap_check=np.hypot(x[o-1]-x[b],y[o-1]-y[b])-(length[b]+length[o-1])/2
    if high: gap_check=(x[o-1]-x[b])*sign[b]-(length[b]+length[o-1])/2
    pre2=at(id[o],f[k]-25)
    ok_pre=(pre2>=0)&(lead[pre2]==nn)
    # Interval invariants and pre-event values.
    speed=v[k]
    before=v[b]
    dv0=before-v[o-1]
    first_new=np.where(visible,new,0)
    vn=v[first_new-1]
    dtcol=lambda q: np.where(visible,q,np.nan)
    df=dict(ds=ds,rec=no,loc=int(rec.locationId),veh=id[k],old=id[o],new=nn,treat=treat,
            has=visible,frame=f[k],lane=lane[b],x=x[b],y=y[b],kind=vehicle[id[k]],okind=vehicle[id[o]],
            density=dens,v=before,oldgap=oldgap,closing=dv0,old_acc=acc[o-1],acc0=acc[b],
            a1=before-v[k-25],a2=v[k-25]-v[k-50],a3=v[k-50]-v[k-75],
            newspeed=dtcol(vn),newclose=dtcol(before-vn),released=dtcol(chain-oldgap),
            newgap=dtcol(after),chain_error=dtcol(after-chain),geom_error=gap_check-oldgap,
            stable_n=ok_pre,anchor_v=speed,pre_gap_change=oldgap-g[k-25])
    # Index of the next break (strictly later) in a same-ID, same-leader spell.
    def until(breaks):
        return np.minimum.accumulate(np.where(breaks,idx,n)[::-1])[::-1]
    end=until(np.r_[np.diff(id)!=0,True])
    def nextbreak(br):
        return np.r_[until(br)[1:]-1,n-1]
    lane_end=np.minimum(end,nextbreak(lc))
    pair_end=np.minimum(lane_end,nextbreak(change|(g<=0)))
    sec_end=np.minimum(pair_end[k],np.where(treat,n,pair_end[o]-o+k))
    sec_end=np.minimum(sec_end,end[first_new]-first_new+k)
    df.update(follow_frames=end[k]-k,lane_frames=lane_end[k]-k,pair_frames=pair_end[k]-k,
              target_frames=dtcol(sec_end-k))
    qc.update(kept=int(treat.sum()),visible=int((treat&visible).sum()),controls=int((~treat).sum()))
    for h in (2,5,8):
        step=RATE*h
        e=np.minimum(k+step,end[k])
        full=end[k]>=k+step
        stay=lane_end[k]>=k+step
        intact=pair_end[k]>=k+step
        seen=visible&(sec_end>=k+step)
        no=np.minimum(o+step,end[o])
        ne=np.minimum(first_new+step,end[first_new])
        final=np.where(treat,g[e],g[e]+length[no]+g[no])
        dv=v[e]-speed
        for key,val in dict(dv=np.where(full,dv,np.nan),stay=stay,
                            self_lc=(lane_end[k]<end[k])&~stay,full=full,intact=intact,seen=seen,
                            shrink=np.where(seen,after-final,np.nan),
                            front_dv=np.where(seen,v[ne]-v[first_new],np.nan),
                            approach=np.where(seen,v[e]-v[ne],np.nan),
                            direct=np.where(intact,g[k]-g[e],np.nan),
                            finalgap=np.where(seen,final,np.nan)).items():
            df[key+str(h)]=val
    data=pd.DataFrame(df)
    # Detailed acceleration histories only for the departure cohort.
    events=[]
    for ii in np.flatnonzero(treat):
        u=k[ii]
        last=min(u+200,lane_end[u])
        # Longitudinal motion aligned to the index vehicle's travel direction.
        a=acc[u:last+1]
        pos=a>=.3
        runs=np.flatnonzero(np.diff(np.r_[False,pos,False])).reshape(-1,2)
        runs=[(i,j) for i,j in runs if j-i>=10]
        onset=runs[0][0]/25 if runs else np.nan
        for h in (2,5,8):
            e=u+25*h
            if e>last: continue
            sl=slice(u,e+1)
            dur=sum(max(0,min(j,25*h)-i) for i,j in runs)/25
            info=dict(veh=int(id[u]),frame=int(f[u]),h=h,peak=acc[sl].max(),dur=dur,
                      onset=onset if onset+.36<=h else np.nan,already=bool(np.all(acc[u-10:u]>=.3)),
                      pos_delta=(x[e]-x[e-10]-x[u]+x[u-10])*sign[u]/.4 if high else np.nan)
            if visible[ii] and e<=sec_end[ii]:
                j=first_new[ii]
                diff=v[sl]-v[j:j+25*h+1]
                gg=g[sl]
                assert np.all(gg>0)
                info.update(high=bool((np.maximum(diff,0)**2/(2*gg)>3.4).any()),
                            ttc2=bool((2*diff>gg).any()),min_g=gg.min(),
                            area=after[ii]-gg[-1]-np.trapezoid(diff,dx=.04))
            events.append(info)
    ev=pd.DataFrame(events)
    out=BASE/tag
    data.to_parquet(str(out)+'.parquet',index=False)
    ev.to_csv(str(out)+'_response.csv',index=False)
    Path(str(out)+'.json').write_text(json.dumps(qc,indent=2))
    print(tag,qc["kept"],qc["visible"],qc["controls"],flush=True)
    return qc

if __name__=='__main__':
    mode=sys.argv[1]
    if mode=='pilot':
        jobs=PILOT
    elif mode=='all':
        gate=json.loads((BASE/'pilot_pass.json').read_text())
        assert gate['script']==digest(__file__) and gate['passed']
        jobs=[(ds,k) for ds,ks in [('highD',range(1,61)),('exiD',range(93))] for k in ks if (ds,k) not in PILOT]
    else: raise ValueError(mode)
    with ProcessPoolExecutor(int(sys.argv[2])) as pool:
        checks=list(pool.map(run,jobs))
    (BASE/(mode+'_qc.json')).write_text(json.dumps(checks,indent=2))
