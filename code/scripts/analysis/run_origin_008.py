"""Opt-in lane-of-origin check for the six identified requests. Each job has a fresh process."""
import sys
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor
from origin_scope_008 import OUT,RUNS,RAW,check,read,hashfile,file_write,DT
import run_strategy_008 as original

class OriginQueue:
    """Execution view of the existing request dictionary. The controller owns order creation."""
    def __init__(self):
        self.src={}
        self.pending={}
        self.bound={}
        self.k=-1
        self.lane=None
        self.expired=[]
        self.removed=[]
    def __len__(self):
        return len(self.src)
    def keys(self):
        # The kernel mutates its lane array in place at the end of each step.
        # Reject stale entries BEFORE it checks readiness or chooses a target.
        assert not self.pending
        for i in self.src:
            if self.lane[i]!=self.bound[i]:
                self.pending[i]=dict(vid=int(i),frame=self.k+1,time=(self.k+1)*DT,
                    orig=self.bound[i],now=int(self.lane[i]),ready=float(self.src[i]))
        return [i for i in self.src if i not in self.pending]
    def __getitem__(self,i):
        assert self.lane[i]==self.bound[i]
        return self.src[i]
    def __delitem__(self,i):
        assert self.lane[i]==self.bound[i]
        self.removed.append((int(i),self.k+1))
        del self.src[i]
    def enter(self,k,lane,src):
        assert self.src is src and self.k+1==k
        assert self.lane is None or lane is self.lane
        self.lane=lane
        self.k=k
        # Flush after the base recorder observes genuine executions, before the
        # decision observer counts incentive revocations. No invalid order is executable.
        for i,e in self.pending.items():
            assert e['frame']==k and self.lane[i]!=self.bound[i]
            del self.src[i]
            self.expired.append(e)
        self.pending.clear()
    def register(self):
        for i in self.src:
            self.bound.setdefault(i,int(self.lane[i]))
            assert self.bound[i]==self.lane[i]

def tests():
    q=OriginQueue()
    lane=[0,0,0]
    q.enter(0,lane,q.src)
    q.src.update({0:1.,1:2.,2:3.})
    q.register()
    assert q.keys()==[0,1,2] and q[2]==3.
    del q[0]
    q.enter(1,lane,q.src)
    q.register()
    lane[1]=1
    assert q.keys()==[2]
    q.enter(2,lane,q.src)
    assert list(q.src)==[2] and len(q.expired)==1 and q.removed==[(0,1)]
    lane[1]=0
    assert q.keys()==[2] and q[2]==3.

def revision():
    return {p.name:hashfile(p) for p in (Path(__file__),OUT/'scope.json')}|original.version()

def saved(a,s):
    tag=f'{a}_{s}'
    p=RUNS/f'{tag}_run.json'
    if not p.exists():return None
    r=read(p)
    assert r['guard_version']==revision() and r['hashes']==original.version()
    assert r['saved']=={tag+x:hashfile(RUNS/(tag+x)) for x in original.SUFFIX}
    return r

def run(job):
    import hdm_core_v3 as core
    import run_076_periodic as bind
    a,s=job
    if saved(a,s): return
    q=OriginQueue()
    engine=core.run
    call=bind.run_one
    save=original.file_write
    def kernel(**kw):
        assert not kw['lc_auto'] and not kw['lc_trigger']
        q.src=kw['lc_trigger']
        return engine(**(kw|dict(lc_trigger=q)))
    def wrapper(*args,**kw):
        observer=bind.ControllerHook
        class Guarded(observer):
            def __call__(self,**state):
                q.enter(state['k'],state['lane'],self.lc_out)
                acc=super().__call__(**state)
                q.register()
                return acc
        bind.ControllerHook=Guarded
        try:return call(*args,**kw)
        finally:bind.ControllerHook=observer
    def publish(p,r):
        if p.name==f'{a}_{s}_run.json':
            act=read(RUNS/f'{a}_{s}_actions.json')
            assert q.k==6399 and not q.pending
            assert len(q.bound)==r['n_orders']
            assert set(q.removed)=={(i['veh_id'],round(i['t_start']/DT)) for i in act['completed_or_started']}
            r.update(guard_version=revision(),origin_expired=q.expired,origin_lane=q.bound)
        save(p,r)
    original.OUT,original.RUNS=OUT,RUNS
    core.run,bind.run_one,original.file_write=kernel,wrapper,publish
    try:
        original.simulate(a,s)
        assert saved(a,s)
    finally:
        core.run,bind.run_one,original.file_write=engine,call,save

if __name__=='__main__':
    tests()
    scope=read(OUT/'scope.json')
    assert scope['source']==check() and scope['script']==hashfile(Path(__file__).with_name('origin_scope_008.py'))
    assert sys.argv[1] in ('pilot','rest')
    pilot=sys.argv[1]=='pilot'
    if not pilot:
        rec=read(OUT/'pilot_checks.json')
        assert rec['passed'] and rec['version']==revision()
        assert rec['script']==hashfile(Path(__file__).with_name('audit_origin_008.py'))
        for j in scope['jobs']:
            if j['seed']==257:assert saved(j['arm'],257)
    jobs=[(j['arm'],j['seed']) for j in scope['jobs'] if (j['seed']==257)==pilot and not saved(j['arm'],j['seed'])]
    print('missing',jobs,flush=True)
    if jobs:
        with ProcessPoolExecutor(max_workers=3,max_tasks_per_child=1) as pool:list(pool.map(run,jobs))