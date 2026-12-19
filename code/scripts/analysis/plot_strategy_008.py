"""Review figure. Every number comes from an archived 008 table."""
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
import pandas as pd
import numpy as np
from prepare_strategy_008 import OUT
plt.rcParams.update({'font.family':['Microsoft YaHei','DejaVu Sans'],'font.size':10,'pdf.fonttype':42,
                     'axes.unicode_minus':False,'axes.spines.top':False,'axes.spines.right':False})
ink='#192F43'; muted='#516273';teal='#007973';ochre='#BE551D'
def plot():
    c=pd.read_csv(OUT/'contrasts.csv').query('metric=="edi"').set_index(['sample','contrast'])
    rev=pd.read_csv(OUT/'reversals.csv')
    fig=plt.figure(figsize=(12,7.7),facecolor='white')
    fig.text(.055,.93,'ETA 限制与反向执行核查',fontsize=21,color=ink,weight='bold')
    fig.text(.055,.883,'45 m 主工况   /   20 个同种子配对块   /   10 组策略',color=muted,fontsize=11)
    ax=fig.add_axes([.21,.20,.33,.51])
    fig.text(.055,.794,'A    加上 ETA 限制的区域 EDI 变化',fontsize=13,color=ink,weight='bold')
    ax.axvline(0,ls='--',color='#94A7AD',zorder=0)
    labels=[];ys=[]
    for j,(key,label) in enumerate([('L2-L3','仅换道'),('B1L2-B1L3','距离减速＋换道')]):
        for i,(s,n,color) in enumerate([('all','全样本',ink),('aligned','无反向',teal),('aligned_clean','无反向且无接触',ochre)]):
            r=c.loc[s,key]
            y=6-j*4-i
            ax.plot([r.lo,r.hi],[y,y],color=color,lw=2)
            ax.scatter(r['mean'],y,color=color,s=36)
            ax.text(r['mean'],y+.2,f"{r['mean']:+.1f}",color=color,ha='center')
            labels.append(n+'  n='+str(int(r.n)));ys.append(y)
        ax.text(-30,6.82-4*j,label,weight='bold',color=ink)
    ax.set(xlim=(-11,65),ylim=(-.6,7.45),yticks=ys,yticklabels=labels,xlabel='EDI 配对均值差与 95% 区间（m/s）')
    ax.spines['left'].set_visible(False);ax.tick_params(axis='y',length=0)
    fig.text(.577,.794,'B    旧请求如何导致车辆换回原道',fontsize=13,color=ink,weight='bold')
    ax=fig.add_axes([.683,.20,.274,.51])
    colors=[ink,teal,ochre]
    for j,r in rev.iterrows():
        y=5-j
        ax.plot([r.order_s,r.return_end],[y,y],color='#D7E0E6',lw=2)
        ax.plot([r.natural_start,r.natural_end],[y,y],color=teal,lw=6)
        ax.plot([r.return_start,r.return_end],[y,y],color=ochre,lw=6)
        ax.scatter(r.order_s,y,s=35,color=ink)
    ax.set(yticks=range(5,-1,-1),yticklabels=[f's{r.seed}  {r.arm}  #{r.vid}' for r in rev.itertuples()],
           xlabel='仿真时间（s）',xlim=(15,99),ylim=(-.6,6.5))
    ax.spines['left'].set_visible(False);ax.tick_params(axis='y',length=0)
    ax.legend(handles=[Line2D([0],[0],lw=3,color=t,label=l) for t,l in zip(colors,['发请求','自然换出','挂单换回'])],
              loc='upper center',frameon=False,ncol=3,handlelength=1,columnspacing=.8,fontsize=9)
    fig.text(.055,.068,'左图用相同的十组种子筛选规则。正值表示保留 ETA 限制时 EDI 更高。右图每行代表一次执行，s257 同一车辆在三组中均发生换回。',color=muted,fontsize=10)
    for suffix in ['pdf','png']:fig.savefig(OUT/f'eta_audit.{suffix}',dpi=135)
    plt.close(fig)
if __name__=='__main__':plot()
