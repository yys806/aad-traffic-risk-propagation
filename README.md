# AAD

研究联网车辆接收远端风险消息后，车辆动作与目标区域交通风险的变化。

- [仿真](code/scripts/hdm/) · [分析](code/scripts/analysis/) · [可复用实现](code/src/) · [测试](code/tests/)
- [定义](docs/research/definitions/) · [旧证据](docs/evidence/) · [论文材料](paper/)
- dataset/ 与 code/outputs/ 保存本机输入和结果，完整实验数据不随 Git 提供。

从项目根执行 python -B code/scripts/hdm/step0_assertions_187.py 做静态回归。具备本地迁入结果时执行 python -B code/scripts/analysis/paired_statistics.py --selftest 复核配对统计。

本地轨迹如已去重归档，先查看 `code/outputs/storage_archive/` 中对应批次的恢复清单，再按需恢复原路径。恢复流程不需要重跑仿真。

[当前进度](records/进度.md) · [阶段计划](records/Plan.md) · [历史索引](records/history/README.md)
