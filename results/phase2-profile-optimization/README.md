# Phase 2 调度与缓存诊断

**结论**　当前开发集上，降低任务入口等待不等于提高答对吞吐。代表组已经把整轮时间压到与 FIFO 相近，但每轮少答对约 1 题。弹性策略进一步消除了入口等待，又拉长了模型服务时间。最值得隔离测量的运行时开销，是模型每次分配新请求时主动保存、清空其他空闲槽的成本。

本目录区分已有 L4 实测、固定工作量回放、本机功能验证。新实验只用开发集，不改变冻结增长表、原质量门槛或最终选择。队友的 [v2 汇总](../phase2-role-d-restore-credit/report-and-slides.md) 与 [132 轮索引](../phase2-role-d-restore-credit/development-runs.csv) 来自 `c04e154`，包含 `main` 的 `e40d1c5`。索引中有 2,640 次完成、2,009 次答对，长任务超时为 0，另有 50 条告警。所有轮次只有两个不同的到达轨迹哈希，对应同一批 20 道题的轻载和排队档。重复运行不能当成独立题量。

## 1　为什么未超过基线

答对吞吐按每轮的答对题数 × 60 / 从首次计划到达到末次终态的秒数计算，再跨重复取均值。短题 p95 先在每轮已完成短题中计算，再取三轮平均。不能先对分子、分母分别平均再相除。

| 排队档，三轮均值 | 答对 / 20 | 整轮秒 | 答对 / 分钟 | 短题入口秒 | 短题 p95 秒 | 长题每请求服务秒 |
|---|---:|---:|---:|---:|---:|---:|
| 原 FIFO K1 | 15.00 | 204.88 | 4.393 | 0.00 | 26.29 | 1.86 |
| 原 AgentGate 65536 r2 | 14.00 | 203.08 | 4.188 | 20.58 | 75.25 | 2.54 |
| 自适应 K 加回填 | 14.33 | 214.87 | 4.009 | 14.66 | 66.26 | 2.82 |
| 再加弹性预留 | 14.33 | 242.76 | 3.545 | 0.45 | 25.64 | 4.79 |

- **到达与任务准入**　[入口分解](../../role_d/k_diagnostic.md)显示，六个正式候选的排队短题平均用时 59.69 秒，其中 51.34 秒在等进场。18 轮排队中，137 次长题执行遇到队首预算拒绝，短题没有直接被拒。短题等待与长题受阻区间重叠。严格式把所有活跃任务的未来增长相加，工具等待期间也保留。长题首步约 17,862 tokens，连续四道便超过 65,536。回填 2/2 可以绕过部分阻塞，跳过限额仍保护队首。
- **增长估算**　[冻结表](../../role_b/growth-development.json)按独立题而非重复次数计样本。长题第 14 步的预测余量为 2,522，后两步样本不足，回退到 32,768。两类短题也从第 3 步开始使用回退值。迟到的保守估计会抬高逻辑工作集，即使没有新的准入。它无法直接说明 GPU 实际占用。
- **请求与模型**　[历史分解](../phase2-role-d-restore-credit/attribution-and-migration.md)显示，从自适应回填转向弹性预留后，更多长请求在高并发下执行。长题续写的前缀复用约 85%，未显示相应的大幅下降。K 升高时，排队会变短，每次服务却变慢。因请求相互重叠，不能把所有服务秒数相加当整轮用时。日志不足以把答题差异归因于某次缓存驱逐或超额事件。
- **正确率与轻载**　[原调参表](../phase2-c-tuning-20261207/tuning_table.md)中，代表组轻载短题 p95 为 11.5 秒，FIFO 约 10.3 秒。轻载到达间隔 45 秒，最后一道题在 855 秒才到达，压缩模型服务能节省的整轮时间有限。排队档即便整轮只差 1.8 秒，少答对 1 道也会损失约 0.29 道/分钟。原六组均未通过两档质量门槛。
- **独立复测**　另一次 [18 轮同批对照](../phase2-role-d-restore-credit/gpu/independent-results.json) 的 FIFO、弹性、Restore Credit 排队吞吐依次为 4.457、3.401、4.062，短题 p95 依次为 25.877、27.073、89.269 秒。限制恢复额度后，两档超额恢复从 151 次降到 20 次，仍有短题等待。不能拿前一批的 25.64 秒与这一批的 25.877 秒宣称获胜。

## 2　重新核对 54 轮原始服务日志

[分组统计](cache-means.json)来自 D 的已发布归档。每列是排队档每请求平均值，时间单位为毫秒。TTFT 从客户端发请求起算，包含表中的排队时间。

| 请求调度 | 排队 | TTFT | 服务 | Prefill | Decode | 服务残差 | 输出 tokens |
|---|---:|---:|---:|---:|---:|---:|---:|
| FIFO K1 | 3939 | 4998 | 1691 | 453 | 634 | 604 | 25.2 |
| FIFO K2 | 2089 | 3543 | 3084 | 765 | 1631 | 687 | 26.4 |
| FIFO K4 | 1362 | 4130 | 6477 | 1615 | 3710 | 1152 | 26.0 |
| 请求 KV K1，65536 | 4031 | 5084 | 1689 | 452 | 637 | 600 | 25.4 |

**服务残差的来源**　旧分析器以显式 prompt-cache 更新块为界。锁定的 llama.cpp build 11669 另有[独立的空闲槽保存路径](https://github.com/ggml-org/llama.cpp/blob/620d2225cc436ab0b001e3200e590e3b286ef9ab/tools/server/server-context.cpp#L2883-L2896)，位于[显式更新计时](https://github.com/ggml-org/llama.cpp/blob/620d2225cc436ab0b001e3200e590e3b286ef9ab/tools/server/server-context.cpp#L1798)之外。FIFO K1 排队档共 348 个请求，每轮平均 114 次实际保存，14.33 次在块内，99.67 次在块外。块外累计保存约 93,474 MiB/轮，包含重复搬运。

每轮显式更新约 18.76 秒。块外保存行到下一条带时间戳日志的间隔合计约 40.27 秒。两者合计约占每轮 70.07 秒服务残差的 84%。这段间隔包含同步、分配、序列化和日志开销，无法把它当作纯传输耗时或直接承诺节省 40 秒。18 轮 K1 用每轮一个时钟偏移对齐，区间均能落入串行服务时间内，身份由时间推断。K2/K4 不做逐请求缓存归因。

**其他开销**　Agent 两组都做输入计数。KV K1 调度器另查一次输入和槽状态，平均估算约 17.93 毫秒。已有请求积压时，两次模型服务间隔从 FIFO 的 0.11 毫秒变成约 19.21 毫秒，累计差约 2.04 秒/轮。直接决策约 0.01 毫秒。优先验证空闲槽开销，保留独立的请求级预算校验。

## 3　改动与验证边界

1. [共享增长预留](../../agent/shared_growth_gate.py)只在 K1 实验中启用。每个活跃任务保留当前前缀，未来余量取各任务剩余增长的最大值。收到成对的真实输出计数后把已生成量转入前缀。缺失数据保守处理。工具等待不借还额度。任务释放后移除记录。保留请求 KV 上限 65,536、margin 256、headroom 0.90，控制器继续记录反馈，K 上下界均为 1。
2. [启动开关](../../scripts/run_experiment.py)只在保留组加入 [`--no-cache-idle-slots`](https://github.com/ggml-org/llama.cpp/blob/620d2225cc436ab0b001e3200e590e3b286ef9ab/common/arg.cpp#L1735-L1741)。保持统一 KV、8 个槽、8,192 MiB 主机缓存。显存压力下运行时仍可能[清除空闲槽](https://github.com/ggml-org/llama.cpp/blob/620d2225cc436ab0b001e3200e590e3b286ef9ab/tools/server/server-context.cpp#L1810-L1833)，需要检查重算、复用与正确数。
3. [固定工作量回放](replay.json)使用真实事件顺序、工具等待、原服务时间和实际输出长度，在虚拟时钟上运行生产任务队列及闸门。12 条 K1 记录的无闸门重放与日志的 p95 及整轮时长误差均小于 5 毫秒。没有调用模型、重新评分或预测新的 GPU 速度。

| 基于三轮 FIFO K1 排队记录的回放 | 短题平均入口秒 | 短题 p95 秒 | 整轮秒 | 逻辑超预算秒 |
|---|---:|---:|---:|---:|
| 无闸门 | 0 | 26.29 | 204.87 | 不适用 |
| 严格预留 | 25.02 | 83.27 | 211.81 | 28.66 |
| 严格预留加回填 | 15.50 | 77.20 | 212.51 | 31.15 |
| 共享增长加回填 | 0 | 26.29 | 204.87 | 74.89 |

新方案在这些轨迹上没有拒绝准入，也没有实际回填，调度效果相当于无闸门。排队时观测到的前缀总峰值为 62,888，含增长的逻辑峰值为 95,617。超预算持续时间上升是明确风险。不能把降低峰值写成实现硬预算，也不能把入口改善写成超越 FIFO。

[本机真实模型探针](local-probe.jsonl)使用 Apple M2 Pro、llama.cpp 8345f33、Qwen2.5 1.5B Q4_K_M、8,192 上下文、4 槽、512 MiB 主机缓存，三段合成对话各请求三次。四组均完成并排空，响应摘要一致。默认两组各有 8 次块外保存，保留两组均为 0。探针只验证路径和开关，不外推 L4 性能。

## 4　复算与同机实验

在仓库根目录执行，输出路径须为新文件。

```bash
uv run python -m scripts.phase2_reproduce_growth
uv run python -m scripts.phase2_cache_profile --summary-only \
  --archive results/phase2-d-development-20261207/replay-evidence.tar.gz \
  --output work/cache-means.json
uv run python -m scripts.phase2_gate_replay > work/replay.json
uv run python -m scripts.phase2_idle_probe --server "$SERVER" --model "$MODEL" --out work/local-probe
```

L4 试验使用干净提交、实际机器镜像与本机编译产物。固定 D 的原排队轨迹，每 3 秒到达一题，5 道 GSM8K、5 道 HotpotQA、10 道 LongQA。以下命令在已批准的机器上运行，`$MINUTES` 取自动关机前实际可用的批准时长，按实际实例价格填入 `$RATE`。

```bash
P=work/profile
uv run python -m scripts.phase2_profile_pilot --model-file "$MODEL" --image-id "$AMI" \
  --repeats 3 --out "$P/pilot.toml"
uv run python -m scripts.phase2_experiment plan --stage pilot --spec "$P/pilot.toml" --plan "$P/plan.json"
uv run python -m scripts.phase2_aws_prepare record-approval --plan "$P/plan.json" \
  --out "$P/results" --file "$P/approval.json" --approved-by "$APPROVER" \
  --minutes "$MINUTES" --hourly-usd "$RATE"
uv run python -m scripts.phase2_experiment run --stage pilot --spec "$P/pilot.toml" \
  --plan "$P/plan.json" --out "$P/results" --approval "$P/approval.json" \
  --llama-server "$SERVER" --model-file "$MODEL" --resume
uv run python -m scripts.phase2_profile_results --results "$P/results" > "$P/paired.json"
```

先在同一种缓存设置下比较共享闸门和 FIFO，再在同一调度下比较开关。核对逐轮答对数、长题超时、短题 p95、模型服务、缓存保存、强制清槽、请求预算与逻辑超额。单档试验无法决定冻结。原协议要求轻载及排队各自满足答对数不降、长题超时率最多增加 5 个百分点、短题 p95 最多增加 10%。原来的 `no-eligible-candidate` 结论不变。
