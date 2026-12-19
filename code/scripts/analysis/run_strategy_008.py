"""Local policy variants. Each spawned process handles one job using the accepted 007 recorder."""
from concurrent.futures import ProcessPoolExecutor
import argparse, traceback
import numpy as np
from prepare_strategy_008 import OLD, OUT, SEEDS, NEW, hashfile, file_write, read
import run_controller_007 as base
from pathlib import Path

RUNS=OUT/'runs'
DESIGN=OUT/'design.json'
SUFFIX=('.npz','_detail.npz','_actions.json','_events.json','_decisions.npz')
def version():
    return base.hashes() | {p.name:hashfile(p) for p in (Path(__file__),DESIGN,Path(__file__).with_name('prepare_strategy_008.py'))}

def receipt(a,s,verify=True):
    tag=f'{a}_{s}'
    p=RUNS/f'{tag}_run.json'
    if not p.exists():return
    r=read(p)
    assert r['hashes']==version() and (a,s)==(r['arm'],r['seed'])
    if verify:
        assert r['saved']=={tag+x:hashfile(RUNS/(tag+x)) for x in SUFFIX},tag
    return r

def simulate(a,s):
    import controller_v7 as ctrl
    import run_076_periodic as bind
    import mobil
    alpha=read(DESIGN)['alpha']
    b2=a.startswith('B2')
    has_b=a.startswith('B')
    lane=a!='B2'
    bias=a.endswith(('L2','L3'))
    gate=a.endswith('L2')
    mode='blanket' if b2 else 'gradient' if has_b else 'lanechange'
    tag=f'{a}_{s}'
    base.RUNS=RUNS
    base.OFFSETS[a]=(has_b,lane)
    old_call,old_config,old_gain,old_hook=bind.run_one,ctrl.ControllerConfig,mobil.incentive_only,bind.ControllerHook
    logs=[]
    cancels=[]
    gains={}
    def watch_gain(i,x,v,idx,cur,tgt,**kw):
        value=old_gain(i,x,v,idx,cur,tgt,**kw)
        gains.setdefault(int(i),[]).append((float(value),int(tgt)))
        return value
    class Observer(old_hook):
        def __call__(self,**args):
            k,t=args['k'],args['t']
            gains.clear()
            before=set(self.lc_out)
            n=len(self.v2_log)
            acc=super().__call__(**args)
            issued={o['vid'] for o in self.v2_log[n:]}
            removed=before-set(self.lc_out)
            for i in removed:cancels.append(dict(vid=int(i),time=float(t),frame=int(k)))
            if bias:
                assert issued|removed <= gains.keys()
                for i,choices in gains.items():
                    g,target=max(choices,key=lambda c:c[0])
                    m=self.v2_msg[i]
                    D=(m['x_src']+self.w_tail*max(0.,t-m['t_evt'])-args['x'][i])%self.period
                    eta=D/max(args['v'][i]-self.w_tail,.001)
                    logs.append((k,i,target,g,eta,D,i in issued,i in removed,i in self.lc_out))
            return acc
    def invoke(*args,**kw):
        patched=ctrl.ControllerConfig
        def config(**opts):
            if b2:opts['factor']=alpha
            return patched(**opts)
        ctrl.ControllerConfig=config
        kw['msg_mode']=mode
        kw['hook_kw'].update(v2_mobil_bias=3. if bias else 0.,v2_bias_require_eta=gate)
        out,z=old_call(*args,**kw)
        hook=z['_hook']
        assert hook.msg_mode==mode and hook.v2_bias_require_eta==gate and not hook.oracle_tail
        assert hook.v2_mobil_bias==(3. if bias else 0.) and hook.v2_bias_a_th==.2
        assert not b2 or hook.ctl.config.factor==alpha
        assert bool(logs)==bias and (not lane or hook.tau_react==1.)
        # Preserve native double precision positions and speeds as well as all accelerations.
        names=('k','vid','best_lane','gain','eta','D','ordered','cancel','pending')
        dtypes=('i2','i2','i1','f8','f8','f8','?','?','?')
        mat=np.asarray(logs).reshape(-1,len(names))
        base.npz(RUNS/f'{tag}_decisions.npz',**{name:mat[:,j].astype(dtypes[j]) for j,name in enumerate(names)},
                 x64=z['hist_x'],v64=z['hist_v'],acc=z['hist_a'])
        return out,z
    # Publish only a complete five-file receipt.
    def save(p,r):
        if p.name==tag+'_run.json':
            r.update(hashes=version(),cancelled=cancels,mode=mode,
                     switches=dict(brake=has_b,lane=lane,bias=3. if bias else 0.,requires_eta=gate or a=='B2L1',
                                   message_fallback=False,alpha=alpha if b2 else None))
            q=RUNS/f'{tag}_decisions.npz'
            r['saved'][q.name]=hashfile(q)
        file_write(p,r)
    base.file_write=save
    bind.run_one,bind.ControllerHook,mobil.incentive_only=invoke,Observer,watch_gain
    try:
        return base.simulate(a,s)
    finally:
        bind.run_one,ctrl.ControllerConfig,mobil.incentive_only,bind.ControllerHook=old_call,old_config,old_gain,old_hook
        base.file_write=file_write
        base.RUNS=OLD/'runs'

def run(job):
    try:
        r=simulate(*job)
        return r['edi_far']
    except Exception:
        from time import time_ns
        file_write(OUT/f'failure_{job[0]}_{job[1]}_{time_ns()}.json',dict(error=traceback.format_exc(),version=version()))
        raise

def gate(name):
    r=read(OUT/f'{name}_pass.json')
    assert r['passed'] and r['version']==version() and r['audit']==hashfile(Path(__file__).with_name('audit_strategy_008.py'))
    assert all(hashfile(RUNS/key)==v for key,v in r['receipts'].items())

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('stage',choices=['pilot','contact','batch'])
    p.add_argument('--workers',type=int,default=6)
    args=p.parse_args()
    RUNS.mkdir(exist_ok=True)
    assert read(DESIGN)['old']==hashfile(OLD/'final_checks.json') and base.hashes()==read(OLD/'final_checks.json')['run_hashes']
    if args.stage!='pilot':gate('pilot')
    if args.stage=='batch':gate('contact')
    ss={'pilot':[240],'contact':[244,257],'batch':SEEDS}[args.stage]
    jobs=[(a,s) for s in ss for a in NEW if not receipt(a,s)]
    print(args.stage,len(jobs),flush=True)
    if jobs:
        with ProcessPoolExecutor(max_workers=min(len(jobs),args.workers),max_tasks_per_child=1) as pool:
            list(pool.map(run,jobs))
