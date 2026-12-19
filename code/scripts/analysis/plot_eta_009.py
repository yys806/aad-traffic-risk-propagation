"""Plot the paired ETA diagnostics and independently verified replay contrasts."""

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.font_manager as fonts
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from eta_attribution_009 import OUT
from run_controller_007 import read


def main():
    receipt=read(OUT/"replay_batch_results.json")
    assert receipt["verified"]
    font=Path("C:/Windows/Fonts/msyh.ttc")
    if font.is_file():
        fonts.fontManager.addfont(font)
        plt.rcParams["font.family"]=fonts.FontProperties(fname=font).get_name()
    plt.rcParams["axes.unicode_minus"]=False
    plt.rcParams.update({"axes.spines.top":False,"axes.spines.right":False,
                         "figure.dpi":150,"axes.labelsize":10,"font.size":10})
    fig,axes=plt.subplots(2,2,figsize=(12,8.2),layout="constrained")
    fig.suptitle("ETA 规则改变了区域风险出现的位置、时段与构成",weight="bold",fontsize=16)
    palette=["#236074","#bd552a"]
    labels={"L2-L3":"仅换道","B1L2-B1L3":"距离减速和换道"}
    tab=pd.read_csv(OUT/"offline_phase_mean.csv")
    ax=axes[0,0]
    for j,(pair,label) in enumerate(labels.items()):
        q=tab[tab.pair==pair]
        ax.bar(np.arange(len(q))+(j-.5)*.34,q.edi_diff,.34,color=palette[j],label=label)
    ax.axhline(0.,color="#777",lw=.8)
    ax.set_xticks(np.arange(len(q)),[f"{a:g}–{b:g}" for a,b in zip(q.start,q.end)])
    ax.set_xlabel("仿真时段（s）")
    ax.set_ylabel("平均区域 EDI 差（m/s）")
    ax.set_title("A　风险差集中在 80–200 s",loc="left")
    ax.legend(frameon=False,loc="upper left",fontsize=9)

    tab=pd.read_csv(OUT/"offline_summary.csv").query("sample=='all'").set_index(["pair","metric"])
    ax=axes[0,1]
    terms=["exposure_component","high_share_component","excess_mean_component"]
    for j,(pair,label) in enumerate(labels.items()):
        q=tab.loc[pair].loc[terms]
        pos=np.arange(3)+(j-.5)*.34
        ax.bar(pos,q["mean"],.34,color=palette[j],label=label)
        ax.errorbar(pos,q["mean"],yerr=[q["mean"]-q.lo,q.hi-q["mean"]],fmt="none",color="#444",capsize=2,lw=.9)
    ax.axhline(0.,color="#777",lw=.8)
    ax.set_xticks(np.arange(3),["区域车时","超阈占比","超阈强度"])
    ax.set_ylabel("对区域 EDI 差的分账（m/s）")
    ax.set_title("B　有减速时，超阈强度贡献更大",loc="left")

    ax=axes[1,0]
    table=pd.read_csv(OUT/"replay_batch_estimates.csv").query("sample=='all' and metric=='edi'").set_index("contrast")
    controls={"Count-L3":"减少 L3 请求数量","L2-Count":"ETA 与等计划配额对照",
             "Late-Early":"同车延后 3 s","Inside-Near":"同钟区内与近源区外选车",
             "Content-L2":"队尾位置偏移 600 m","Adopt-L2":"约半数具有响应资格"}
    q=table.loc[list(controls)]
    ypos=np.arange(len(q))
    ax.errorbar(q["mean"],ypos,xerr=[q["mean"]-q.lo,q.hi-q["mean"]],fmt="o",color=palette[0],capsize=3)
    ax.set_yticks(ypos,[f"{label}（{n} 对）" for label,n in zip(controls.values(),q.n)])
    ax.axvline(0.,color="#777",lw=.8)
    ax.invert_yaxis()
    ax.set_xlabel("平均区域 EDI 差及 95% 区间（m/s）")
    ax.set_title("C　受控回放",loc="left")

    ax=axes[1,1]
    feedback=pd.DataFrame(read(OUT/"feedback.json")["estimates"]).set_index("metric")
    keys={"native_hdm":"自然跟驰加速度","message_ceiling":"消息加速度上限",
          "exclusive_eta":"仅有 ETA 臂有指令","exclusive_open":"仅无 ETA 臂有指令"}
    q=feedback.loc[list(keys)]
    pos=np.arange(len(q))
    ax.barh(pos,q["mean"],color=[palette[1] if value<0 else palette[0] for value in q["mean"]],height=.57)
    ax.errorbar(q["mean"],pos,xerr=[q["mean"]-q.lo,q.hi-q["mean"]],fmt="none",color="#444",capsize=3,lw=.9)
    ax.set_yticks(pos,list(keys.values()))
    ax.axvline(0.,color="#777",lw=.8)
    ax.invert_yaxis()
    ax.set_xlabel("有 ETA − 无 ETA 的实际减速作用量（m/s）")
    ax.set_title("D　联合组的减速反馈",loc="left")
    fig.savefig(OUT/"eta_mechanisms.png",dpi=200,facecolor="white")
    plt.close(fig)


if __name__=="__main__":
    main()
