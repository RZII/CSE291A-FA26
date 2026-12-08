# Phase 2 正式开发集调参 · 2026-12-07

**选择结果为 `no-eligible-candidate`，`chosen=null`。** 六组候选均未满足现行质量约束，因此没有生成最终 AgentGate 参数冻结记录。该决定来自团队的原始选择规则。最终四组计划需要合格且已冻结的 AgentGate 证据，现行入口会阻止直接进入四组留出对比。留出集未运行。

## 产生结论的证据

在原 AWS g6.2xlarge/L4 环境用 `0377dae` 运行 36 轮。六组固定的工作集预算和 reuse 阈值、两档到达率、每档三次，六条配对任务轨迹与 D 开发基线逐条一致。每轮 20 道开发题。全部 720 次任务执行正常完成，542 次答对，零失败、超时、拒绝或取消。36 轮均排空并通过审计。12 轮有主机内存采样间隔警告，采样峰值可能漏掉间隔内的瞬时峰值。

按 [C-3 原协议](../../role_c/README.md) 在每档比较三轮均值，短任务成功 p95 最多高于 FIFO K=1 的 10%，平均答对数至少与之持平，长任务超时率最多高 5 个百分点。实际结果：

| 指标 | 轻载 | 排队 |
|---|---:|---:|
| FIFO 短任务成功 p95 | 10.26 s | 26.29 s |
| 允许上限（FIFO × 1.10） | 11.29 s | 28.92 s |
| 六组候选短任务成功 p95 范围 | 11.43–11.53 s | 75.25–208.61 s |
| 候选平均答对数相对 FIFO 的差值 | −0.33 至 0.00 | −1.33 至 −0.33 |

长任务超时率条件在两档均满足。六组在两档都超过短任务 p95 上限，排队档六组平均答对数均低于基线。吞吐排名不能替代质量门槛。这批实验支持开发集上的选择判定，尚无留出结果。

- [固定调参 spec](tuning.toml)、[正式计划](tuning-plan.json) 和 [已完成矩阵](matrix-state.json)，设计 SHA-256 为 `2203e3c0a04fa7e98dbe773b702aa36cf20e47a2dc05de4050f2e1cac3767749`。
- [原始选择证据](tuning-evidence.json)、[调参记录表](tuning_table.md)、[候选逐轮 CSV](tuning_table.csv)、[36 轮指标摘要](runs.csv) 与 [交付物 SHA-256](evidence.sha256)。选择证据 SHA-256 为 `87c313f1bc96dffa88f9aa50b9c92c463b7fb9474977e577f2b5161781074238`。本地独立复算的所有候选指标及门槛判定一致。
- [正式冻结增长表](../../role_b/growth-development.json) 及 [SHA-256](../../role_b/growth-development.sha256) 保持原样，未重新拟合。基线选点、批准审计及来源见 [D 的正式基线](../phase2-d-development-20261207/README.md)。
- [原始归档 SHA-256](tuning-raw.sha256)。完整 `tuning-raw.tar.gz` 已在 D 本地验证后解包，也保存在原实例留存 EBS 的 `~/phase2-development-6aa1230/tuning-delivery-0377dae/`。原始基线仍在同一 EBS 的 `~/phase2-development-6aa1230/results/`。冻结 spec 中的绝对路径是 AWS 路径。
- [费用依据](budget.json) 与 [关闭时间](results-closed-utc)。实例从启动至结果关闭约 5.81 小时，估算约 $5.75，实际账单及停止后 EBS 留存另计。下载校验后于 12 月 7 日约 19:42 PST 请求 Stop，随后 TCP 22 离线。EC2 控制面终态需要账户持有人核验。

## C 接手

当前交付物是可复算的负结果。请团队先确认留出实验协议是否继续，或是否缩小问题范围。按原协议无法构建包括完整 AgentGate 的四组最终计划。若团队调整实验范围，应在接触留出数据前记录范围、策略、配置、验收条件和授权。正式参数只能来自符合所批准规则的开发实验；保持现有选点证据完整。不要把候选组的吞吐排序作为已通过质量门槛的冻结证据。

恢复原始归档后，可按 [C-3 运行手册](../../role_c/README.md) 复算。使用固定代码 `0377dae`，将 `D_DIR` 指向原开发目录，`C_DIR` 指向已解包的调参证据目录，并使用新输出路径：

```bash
uv run python -m scripts.phase2_selection tuning \
  --development "$D_DIR/results" --tuning "$C_DIR/tuning-results" \
  --output "$RECHECK_EVIDENCE"
uv run python -m scripts.phase2_c_table --baseline "$D_DIR/baseline.json" \
  --tuning "$RECHECK_EVIDENCE" --out "$RECHECK_TABLE_DIR"
```
