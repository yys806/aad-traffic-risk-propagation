"""Reconstruct overlap using full precision trajectories, including seam pairs."""
import numpy as np
from run_strategy_008 import RUNS, read
from risk_crosscheck_003 import event_frames, h, DT, L, CAR
from edi_metrics import zone_mask

def contacts(tag, rounded=False):
    with np.load(RUNS/f'{tag}.npz') as z:
        lane=z['lane']
        if rounded:x=z['x'].astype(float)
    if not rounded:
        with np.load(RUNS/f'{tag}_decisions.npz') as z:x=z['x64']
    zone=zone_mask(x,x[400,0],L)
    y=(lane+.5)*h.LANE_WIDTH
    for k,active in enumerate(event_frames(read(RUNS/f'{tag}_events.json'),lane)):
        for i,b,yy in active:y[k,i]=yy
    w=np.argsort(x%L,axis=1)
    xx=np.take_along_axis(x%L,w,axis=1)
    yy=np.take_along_axis(y,w,axis=1)
    hits=[]
    for d in range(1,w.shape[1]):
        dx=np.roll(xx,-d,axis=1)-xx
        dx[:,-d:]+=L
        close=dx<=CAR
        close[:401]=False
        if not close.any():break
        dy=np.abs(yy-np.roll(yy,-d,axis=1))
        for k,j in np.argwhere(close&(dy<h.VEH_WIDTH)):
            p,q=int(w[k,j]),int(w[k,(j+d)%w.shape[1]])
            hits.append(dict(frame=int(k),time_s=k*DT,car1=p,car2=q,separation_x=dx[k,j],separation_y=dy[k,j],
                             zone_car1=bool(zone[k,p]),zone_car2=bool(zone[k,q])))
    return hits
