"""Audit old logs separately. No legacy configuration is substituted into the new design."""
from prepare_strategy_008 import OUT, SEEDS, hashfile, file_write
from pathlib import Path
import pandas as pd
import numpy as np
import json
ROOT=Path('code/outputs/migrated/batchlogs')
def main():
    files=['final_accept20','confirm_260-299_A0','y3_1a_hw45ext_260-284',
           'y3_1a_hw45_240-259','y3_1a_hw60_240-259','y3_1b_cap15_240-259','y3_1b_cap50_240-259',
           'y3_1c_bias30_240-259','y3_1c_biasE_240-259','y3_2_sigma_240-259',
           'het_s3','het_s6','het_s12','het_s12beta','mobil_ath010','mobil_ath040','mobil_mgap20','mobil_ttclc6',
           'aad-099-ttc6','aad-099-ttc8','aad-099-ttc10']
    data=[]; meta={}
    for name in files:
        f=ROOT/(name+'.jsonl')
        meta[name]=hashfile(f)
        for line in f.read_text(encoding='utf8').splitlines():
            r=json.loads(line)
            if r['seed']>284:continue
            data.append(dict(file=name,hw=r['cfg']['hw'],arm=r['arm'],seed=r['seed'],contact=r['contact'],
                 edi=r['edi_far'],lane=r['lane_changes'],ttc=r['cfg'].get('lc_ttc_min'),code=r.get('code',{}).get('commit')))
    full=pd.DataFrame(data)
    key=['file','arm','seed']
    dup=full[full.duplicated(key,keep=False)]
    dup.to_csv(OUT/'legacy_duplicates.csv',index=False)
    full=full.drop_duplicates(key+['edi','lane','contact'])
    both=full.duplicated(key,keep=False)
    full=full[~both].copy()
    standard=full.query('arm=="A0" and file in ["final_accept20","confirm_260-299_A0"]').set_index('seed')
    groups=[]; pairs=[]
    for (file,arm),p in full.query('arm!="A0"').groupby(['file','arm']):
        local=full[(full.file==file)&(full.arm=='A0')].set_index('seed')
        base=local if len(local) else standard
        if file.startswith('mobil'):assert len(local)==20
        df=p.set_index('seed').join(base[['edi','contact','file','hw']],rsuffix='_0')
        assert (df.hw==df.hw_0).all() and (df.edi_0>0).all()
        df['diff']=df.edi-df.edi_0
        df['ratio']=df.edi/df.edi_0
        pairs.append(df.reset_index())
    u=pd.concat(pairs)
    u.to_csv(OUT/'legacy_pairs.csv',index=False)
    for (file,arm),p in list(u.groupby(['file','arm']))+[(('45m_pooled','GradNoLC'),u[u.file.str.startswith('y3_1a_hw45')])]:
        for sample,b in [('all',p),('clean',p[(p.contact+p.contact_0)==0])]:
            v=b['diff'].to_numpy()
            ci=np.random.default_rng(8008).choice(v,(20000,len(v))).mean(1)
            groups.append(dict(file=file,arm=arm,sample=sample,n=len(b),median_R=b.ratio.median(),up=int(sum(v>0)),
                mean_delta=v.mean(),lo=np.quantile(ci,.025),hi=np.quantile(ci,.975),total_lc_median=b.lane.median(),
                contact_seeds=' '.join(map(str,sorted(b.loc[(b.contact+b.contact_0)>0,'seed'])))))
    stats=pd.DataFrame(groups)
    stats.to_csv(OUT/'legacy_summary.csv',index=False)
    print(stats[stats['sample']=='all'][['file','arm','n','median_R','mean_delta','contact_seeds']].round(3).to_string(index=False))
    def same(f1,f2,aa):
        a=u[u.file.str.startswith(f1)].set_index('seed')
        b=u[(u.file.str.startswith(f2))&(u.arm==aa)].set_index('seed')
        j=a.join(b,how='inner',rsuffix='_2')
        return [len(j),int(((j.edi==j.edi_2)&(j.contact==j.contact_2)&(j.lane==j.lane_2)).sum())]
    eq={}
    for q in [3,6,12]:
        a=u[u.file=='het_s'+str(q)].set_index('seed')
        b=u[u.arm=='V2AdvS'+str(q)].set_index('seed')
        j=a.join(b,how='inner',rsuffix='_2')
        eq[str(q)]=[len(j),int(((j.edi==j.edi_2)&(j.contact==j.contact_2)&(j.lane==j.lane_2)).sum())]
    eq['cap5']=same('y3_1b_cap50','y3_1a_hw45_','V2A1GradNoLC')
    print(eq)
    file_write(OUT/'legacy_audit.json',dict(hashes=meta,common_and_identical=eq,unresolved_duplicates=int(both.sum())))
if __name__=='__main__':main()
