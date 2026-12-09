# CSE 291A Phase 2 成员 D 交付

## 最终开发集交付 · 2026-12-08

已完成 132 轮开发集 GPU 实验，其中原正式实验 90 轮、补充诊断和机制评估 42 轮。最新 18 轮同批配对显示，Restore Credit 改善排队档长题服务和正确吞吐、减少恢复超额，同时恶化短题尾延迟。当前没有通过全部原质量门槛的 AgentGate 候选，原四组协议无法直接冻结最终配置。开发集机制优化已结束。

[最终开发集版本和完整证据](../results/phase2-role-d-restore-credit/) · [英文报告和 PPT 图表](../results/phase2-role-d-restore-credit/report-and-slides.md) · [留出评估协议调整建议，待团队批准](heldout-protocol-proposal.md)

[正式开发集基线 · 54 轮 GPU 结果与 C 交接](../results/phase2-d-development-20261207/README.md)

[正式开发集调参 · 36 轮 GPU 结果与留出实验交接](../results/phase2-c-tuning-20261207/README.md)

从 [当前状态与验收](status.md) 查看已运行的验证、阻塞和继续执行所需条件。

| 内容 | 入口 |
|---|---|
| D Version 1 组会材料 | [英文综述](v1_team_review.md) · [中文代码讲解](v1_explanation_zh.md) · [中文汇报稿](v1_talk_zh.md) |
| Git 基点、已有功能、口径冲突 | [仓库审计](audit.md) |
| 真实 Phase 1、早期 Mac、旧 KV 准入 | [历史证据复核](phase1_review.md) · [逐轮数据](historical/runs.csv) · [历史图 PDF](historical/phase1_aws.pdf) |
| 开放环与轨迹 | [运行器](../agent/open_loop.py) · [轨迹格式](../agent/arrival_trace.py) |
| 请求准入与反馈接入 | [调度器](../scheduler.py) · [A/B/C 接入文档](integration.md) |
| 运行、恢复、预算、GPU 前置检查 | [实验协议与命令](experiment_protocol.md) · [实验 CLI](../scripts/phase2_experiment.py) |
| AWS 与团队交接 | [AWS 命令及分阶段预算](aws.md) · [可发团队群的说明](handoff.md) |
| 实验配置 | [本地测试夹具](../experiments/phase2_role_d_smoke.toml) · [GPU 三题试点](../experiments/phase2_role_d_aws_smoke.toml) · [候选批次](../experiments/phase2_role_d_pilot.toml) |
| 审计、统计、调参辅助 | [重算指标](../scripts/phase2_metrics.py) · [开发集选择规则](../scripts/phase2_selection.py) · [图表](../scripts/phase2_plot.py) |
| 真实 GPU 试点 | [三题配对、实测与验收](validation/aws-pilot-20261127.md) |
| 本地联调 | [验收数据](validation/fixture-checks.json) · [TEST FIXTURE 时序示例](validation/fixture-k-timeline.pdf) |
| 英文报告 | [编译与数据导入](report/README.md) · [PDF 草稿](report/draft.pdf) |

原始 AWS 历史日志沿用 [Phase 1 数据目录](../phase1/data) 与 [AWS 验证归档](../results/aws-validation-20261030/README.md)。本机 TEST FIXTURE 的全量日志、独立尝试状态和生成文件保存在运行命令指定的 `work/` 目录，提交中附带轻量验收证据。
