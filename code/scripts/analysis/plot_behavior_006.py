"""Render paired EDI effects and three-car highD replay for the acceptance report."""
import matplotlib

matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from run_behavior_006 import OUT


def main():
    p=pd.read_csv(OUT/'paired_seeds.csv')
    s=pd.read_csv(OUT/'summary.csv').set_index('case')
    r=pd.read_csv(OUT/'real_replay_paired.csv')
    contacts=pd.read_csv(OUT/'contact_runs.csv')
    cases={'baseline':'Main configuration','clearance':'Earlier leader exit','delay09':'0.9 s delay',
           'mixed_delay':'Mixed delays','two_leaders':'Two leaders (1.0 s)'}
    fig, (a,b)=plt.subplots(1,2,figsize=(11,4.4),layout='constrained',width_ratios=(1.15,1))
    colors=['#234c80','#19796c','#b64942','#946727','#666c78']
    a.axvline(0,color='#6e747e',ls='--',lw=.9)
    for i, (key,name) in enumerate(cases.items()):
        ordered=p.loc[p.case.eq(key)].sort_values('delta')
        values=ordered.delta.to_numpy()
        row=s.loc[key]
        jitter=np.linspace(-.19,.19,len(values))
        hit=ordered.seed.isin(contacts.loc[contacts.case.eq(key),'seed']).to_numpy()
        a.scatter(values[~hit],i+jitter[~hit],color=colors[i],s=19,alpha=.45,linewidth=0)
        a.scatter(values[hit],i+jitter[hit],facecolors='none',edgecolors='#b64942',s=27,lw=1.1,zorder=4)
        a.errorbar(row.delta,i,xerr=[[row.delta-row.delta_lo],[row.delta_hi-row.delta]],
                   fmt='D',ms=5,capsize=3,lw=1.8,color=colors[i],zorder=3)
    a.set_yticks(range(len(cases)),[f'{name}  ({int(s.loc[k,"n"])} pairs)' for k,name in cases.items()])
    a.invert_yaxis()
    a.set_xlabel('Regional EDI difference (message minus no message)')
    a.set_title('A  |  Paired message effect',loc='left',fontweight='bold')
    a.text(.01,-.18,'Dots show seeds. Diamonds show means with 95% bootstrap intervals.\nOpen circles mark pairs with contact in either arm.',
           transform=a.transAxes,fontsize=8,color='#444b54')
    labels=['Observed','At center crossing','0.80 s later','1.50 s later']
    for i,(subset,name) in enumerate([('low','Low speed (23 events)'),('dense','High density (47 events)')]):
        v=r.loc[r.stratum.eq(subset)&r.key.eq('joint')].set_index('case')
        x=np.arange(len(labels))+(i-.5)*.27
        y=np.array([v.loc['center','human'],v.loc['center','model'],
                    v.loc['clearance','model'],v.loc['completion','model']])*100
        b.bar(x,y,width=.25,label=name,color=colors[i])
    b.set_xticks(range(len(labels)),labels,rotation=14,ha='right')
    b.set_ylabel('Accelerated and closed on same target (%)')
    b.set_title('B  |  highD replay on identical inputs',loc='left',fontweight='bold')
    b.legend(frameon=False,fontsize=8,loc='upper right')
    b.set_ylim(0,42)
    for axes in [a,b]:
        axes.spines[['top','right']].set_visible(False)
        axes.tick_params(length=3,labelsize=9)
    fig.savefig(OUT/'behavior_sensitivity.png',dpi=200)
    fig.savefig(OUT/'behavior_sensitivity.pdf')


if __name__=='__main__':
    main()
