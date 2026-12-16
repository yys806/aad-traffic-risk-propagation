# AAD 协作约定

## 接续与授权

- 先读全局规则 D:/shen/OB/RULE/Codex-Research-Rule.md、[当前进度](records/进度.md)和[阶段计划](records/Plan.md)，再查任务、历史错误和实际证据。全局规则在本机维护，其他设备无法读取时须先核实授权。
- 研究者决定立项、任务号、阶段、路线、验收与推进。各项目从 0.0.1 独立计数，实际占号以进度登记为准。组会用 P 加六位日期。每有可验证进展，当轮更新进度和任务档。旧号、失败与勘误保留在 records/history/。
- 在获批范围内自主安排实现细节。外部 Agent 仅限研究者主动指定。未经单独授权不改 OB，不外发未公开材料，不启用远端、付费资源或封存测试集。
- 只保留 main。验收通过或终止时默认推送一次，组会定稿单独推送。提交前检查范围、证据和敏感内容，推送后核实远端。

## 项目约定

- 主线项目，与 DRIFT 分开。定义查 [定义索引](docs/research/definitions/README.md)，变更登记新旧映射、证据与 Overleaf 一致性。旧 AI 摘要和注册表只作历史索引。正文以确认的 Overleaf 版本为准。
- 仿真入口 code/scripts/hdm/run_s1_batch.py，追到 run_076_periodic.py 和 hdm_core_v2.py。区分 HDM 与纯 IDM、区域指标与固定车队、历史参数快照与运行实参。分析用 code/scripts/analysis/，旧 riskprop 工程保留。输入 dataset/，输出 code/outputs/，旧证据在 migrated/，复算另设目录。
- 判据未满足时禁止生成协议锁、提前批跑、打开 locked holdout 或调整阈值。保留空效应与失败，缺失不补零。冲突记录意图、实现、影响和待决事项。先查本地 records/history/核对与勘误.md。
- 公开仓库只推送经核查的代码与非敏感导航。文献用 zotero-me 指向 TJU → AAD（TGJP2TIA）。
