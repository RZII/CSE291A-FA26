# Phase 2 · 有限回填准入

分支 `phase2-agentgate-backfill` 从实际 K=1 诊断部署提交 `3892e036a5eea0fe8f20237e5a98c4260c114b84` 起步。分支内接入了 `main e40d1c5`，包含已合入的 PR #3、A/B 生产组件及先前开发结果。相关未提交工作及原 54+36+6 轮日志保留在原工作区和归档中。

## 日志判断

原 [开环 runner](../agent/open_loop.py) 的 `dispatch` 检查队首，生产 [WorkingSetGate](../agent/working_set_gate.py) 在现有估算用量已经超额，或加上队首估算后超额时拒绝。严格 FIFO 在拒绝后结束这一轮派发，因此不会检查后续任务。请求层的 KV 准入发生在任务启动之后。

从固定 K=1 的原六轮诊断重建严格 FIFO 排队快照。按 `task_arrival/task_start/task_terminal` 维护任务先后顺序，以拒绝事件记录的 `total_working_set_tokens` 计算剩余预算，并用原冻结增长表按类型计算候选首轮估算。排队档三轮有 491 个预算拒绝快照，均是长题队首。其中 60 次活跃估算已经超过预算，431 次还有非负余量但无法容纳队首。轻载档无对应拒绝。

| 每次查看队首之后 | 有可放入的短题的拒绝快照 | 涉及短题执行数 | 涉及被挡长题执行数 |
| --- | ---: | ---: | ---: |
| 1 个位置 | 103 | 9 | 9 |
| 2 个位置 | 355 | 12 | 15 |
| 3 个位置 | 355 | 12 | 15 |
| 整条队列 | 355 | — | — |

每个快照可能是同一队首的重新尝试；12 是逐轮去重后合计的任务执行次数。355 不是预计成功回填次数。回填会改变任务执行和估算的交错，且后续可能触发跳过上限。这个重建只能证明原运行在相应时点有符合初始预算检查的候选。复算命令：

```bash
uv run python -m scripts.phase2_backfill_opportunities \
  --results "$STRICT_K1_DIR/results" --growth role_b/growth-development.json --window 2
```

## 实现与边界

原模式仍默认严格 FIFO。启用方式为同时提供 `--backfill-window 2 --backfill-max-skips 2`。队首拥有第一次真实准入机会。只有明确的预算拒绝才触发按队列顺序扫描；窗口内第一个通过原预算检查的候选立即获得准入。扫描不按任务大小或类型排序，也没有额外的候选预留。代码把每次调用都作为真实准入尝试，拒绝无预留，首次成功必须消费其预留；若启动前过期则立即释放。请求 KV admission、A 的估算和 B 的控制器及增长表保持相同。

窗口取 2，因为它已覆盖日志中的全部可见短题机会，第三个位置没有新增机会。每个队首最多被成功跳过两次，避免把该机制变为长期优先短任务的队列。达到上限后只重试队首；后续任务的通过不会重置计数。队首开始或到期离队后计数才换到下一位。有限负载下，如果活跃任务终态能释放预留，则停止回填后队首最终获准或由原截止机制记为超时。持续过载仍可能使队列增长、任务超时，既有单独运行的超规格机制也没有承诺总占用硬上界。新策略不会新设预算豁免。

成功回填记录 `task_backfill`，含被挡队首、候选偏移及累计次数；触顶记录 `task_backfill_limit`。审计核对配置、顺序、预算拒绝、成功预留和每个队首的跳过上限。原事件和训练证据格式仍可读。比较严格 K=1 与新组时，只有计划显式绑定旧计划 SHA 且参数仅增加两个回填选项，才允许测量代码提交不同；模型、软件与硬件 pins 及实际运行时仍必须匹配。

全量本地回归 296 通过、2 项真实后端用例跳过。两种模式均通过 loopback 模拟后端的生产闸门和控制器链路，包括评分、请求准入及排空。测试还覆盖候选预算不足、头部达到上限后进展、回填时的过期/取消及日志异常释放、原模式顺序和跨代码版本对照约束。

## 六轮真实 GPU 计划

复用原 `agentgate-b65536-r2` 和严格 FIFO gate 六轮。新组固定 `initial=min=max K=1`，工作集预算 65,536，reuse 0.60/0.85，原冻结增长表，请求级 KV 65,536 / 256 / 0.90。两档 × 三次，任务、预定到达、评分配置、运行时和工作集预算逐项锁定。固定 FIFO 和请求 KV 的开发结果保留作参照。新组的唯一计划内策略差异是任务级有界回填。先报告成功回填和触顶次数，再比较入口等待、队首阻塞重叠、请求队列、短题成功 p95、答对吞吐及答对数、长题超时。若短题改善但长任务延迟或超时恶化，必须按既定长题约束报告。若成功回填未发生或很少，不能把变化归因于回填。

沿用旧实测，六轮推理约 0.9 小时；计入准备、审计、下载和停机余量，估计 1.2–1.7 小时，按此前合计 $0.988/小时约 $1.2–1.7。可报批约 $2 的预留，按届时余额、账单延迟和实际费率调整。

使用原 AWS EBS 上严格 FIFO 六轮的 `k1-phase1-recovery/plan.json`。在独立已批准的代码 checkout 中，从原调参 spec 生成新 spec，放在原 spec 同目录以保留 pins 引用。发行时使用新计划和新结果路径：

```bash
uv run python -m scripts.phase2_k_diagnostic_spec \
  --tuning-spec "$TUNING_SPEC" --tuning-plan "$TUNING_PLAN" \
  --reference-profile agentgate-b65536-r2 --strict-k1-plan "$STRICT_K1_DIR/plan.json" \
  --backfill-window 2 --backfill-max-skips 2 --out "$BACKFILL_SPEC"
uv run python -m scripts.phase2_experiment plan --stage k-diagnostic \
  --spec "$BACKFILL_SPEC" --plan "$BACKFILL_PLAN"
uv run python -m scripts.phase2_experiment run --stage k-diagnostic \
  --spec "$BACKFILL_SPEC" --plan "$BACKFILL_PLAN" --out "$BACKFILL_OUT" --approval "$APPROVAL" \
  --llama-server "$SERVER" --model-file "$MODEL" --resume
uv run python -m scripts.phase2_selection k-diagnostic \
  --development "$DEVELOPMENT_OUT" --tuning "$BACKFILL_OUT" --output "$DIAGNOSTIC_EVIDENCE"
```

完成后，用 [既有 K 诊断分析](k_diagnostic.md) 的参数再加 `--fixed-k1 "$STRICT_K1_DIR/results" --backfill "$BACKFILL_OUT"` 复算分项。团队批准前保留本地预览；执行前确认回填协议、正式计划 SHA、实际可用额度和原实例环境，沿用 [AWS 持久运行及停机流程](aws.md)。诊断输出不能替代原 36 轮选择或解锁最终留出计划。当前未启动 AWS。
