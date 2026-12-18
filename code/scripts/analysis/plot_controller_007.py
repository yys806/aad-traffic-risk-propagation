"""Separate the two risk dimensions and the observed action counts visually."""
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from run_controller_007 import OUT

plt.rcParams.update({'font.family':['Microsoft YaHei','DejaVu Sans'], 'axes.unicode_minus':False,
                     'pdf.fonttype':42, 'axes.spines.top':False, 'axes.spines.right':False})


def plot():
    c=pd.read_csv(OUT/'contrasts.csv')
    g=pd.read_csv(OUT/'groups.csv').set_index('arm')
    arms=['Brake','Lane','Both']
    names=['单减速','单换道','减速加换道']
    colors=['#007C79','#3263A0','#A54B20']
    fig,ax=plt.subplots(1,2,figsize=(11.4,5.4),layout='none')
    fig.subplots_adjust(left=.16,right=.96,bottom=.27,top=.75,wspace=.41)
    fig.patch.set_facecolor('#FAFAF7')
    fig.text(.08,.92,'四组控制器对照',fontsize=24,fontweight='bold',color='#172432')
    fig.text(.08,.855,'每个点为相对无消息组的平均配对差，横线为 95% 区间',fontsize=11,color='#4B5962')
    for panel,title,metric,unit in zip(ax,['累计高制动需求','TTC 低于 2 秒的总车时'],['edi','tet_2'],['m/s','车·s']):
        p=c.query('metric==@metric and sample=="all" and a=="A0"').set_index('b').loc[arms]
        panel.set_facecolor('#FAFAF7')
        panel.axvline(0,color='#8D989E',linestyle='--',linewidth=1)
        panel.grid(axis='x',color='#DDDFDC',linewidth=.65)
        for k,(_,row) in enumerate(p.iterrows()):
            y=2-k
            panel.plot([row.lo,row.hi],[y,y],lw=2.6,color=colors[k],solid_capstyle='round',zorder=2)
            panel.scatter(row.diff_mean,y,color=colors[k],s=66,edgecolor='#FAFAF7',zorder=3)
        panel.set_yticks([2,1,0],names,fontsize=11)
        panel.tick_params(axis='y',length=0,pad=8)
        panel.set_ylim(-.6,2.55)
        panel.margins(x=.13)
        panel.set_title(title,fontsize=14,loc='left',pad=12,fontweight='bold')
        panel.set_xlabel(f'相对无消息的差（{unit}）')
        panel.spines[['left','bottom']].set_color('#B3BCBD')
    counts='，'.join(f'{label} {int(g.loc[a,"contact_runs"])}/20' for a,label in zip(['A0',*arms],['无消息',*names]))
    fig.text(.08,.10,'接触运行单列  '+counts,fontsize=10,color='#4B5962')
    fig.text(.08,.055,'45 m 主工况 · 20 个同种子四组块 · 原带兜底 V2A1 不进入四组主表',fontsize=9,color='#667279')
    fig.savefig(OUT/'controller_comparison.png',dpi=195)
    fig.savefig(OUT/'controller_comparison.pdf')


if __name__=='__main__':
    plot()
