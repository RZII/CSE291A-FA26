# A、B、C 接入接口

命令在仓库根目录执行。主实验使用 [矩阵工具](../scripts/phase2_experiment.py)，开放环运行器和调度器也可分别运行。[实验协议](experiment_protocol.md)记录完整的正式配置与运行顺序。

## A 的任务入口

在项目代码中提供 `module:factory`，由运行器调用 `factory(**config)`。矩阵给配置补入 `working_set_budget`。接口类型见 [phase2_api.py](../agent/phase2_api.py)。

| 同步方法 | 入参与返回 |
|---|---|
| `try_admit(offer, now_s)` | `TaskOffer` 只有 `task_id`、`task_type`、`arrival_s`。返回 `AdmissionDecision(allowed, working_set_tokens, reason, total_working_set_tokens)`。允许时立即保留该任务的估算。|
| `observe(event)` | 接收请求准备、发送、请求终态、工具开始、结束及取消。可返回包含 `working_set_tokens`、`total_working_set_tokens`、`reason` 的对象，用于日志。|
| `release(offer, now_s)` | 每个获准开始的任务到终态时调用一次。可返回与 `observe` 相同的观测对象。|

`now_s` 和 `elapsed_s` 共用单调时钟起点。运行器检查队首，收到 `observe` 或终态时重新尝试。工具等待占据活跃任务名额。只在当前任务已经观察到请求输入时使用该估算，首次请求前使用 A/B 的开发集估算与上界。同步回调宜小且可预测。回调异常会使运行失败并保留记录。

## B 的请求反馈

调度器读取 `--adaptive-k module:factory --adaptive-config JSON`。工厂接收 `initial_k`、`min_k`、`max_k`、`reuse_low`、`reuse_high`、`window_requests` 和团队自定义参数。它提供同步的 `on_request_end(feedback)`，由调度器在同一准入锁下串行调用。反馈回调发生在已入队请求结束时，也覆盖可识别的队列拒绝。

| 输入类别 | 字段 |
|---|---|
| 标识 | `run_id`、`task_id`、`task_type`、`agent_id`、`request_id`、`step`（请求头字符串）、`step_id`（整数） |
| 终态和时间 | `status` HTTP 状态、`error`、`ts` Unix 秒、`context_overflow` |
| 估算 | `policy_prompt_tokens`、`policy_output_reservation_tokens`、`policy_reservation_tokens` |
| 运行时计数 | `cache_n`、`prompt_n`、`predicted_n` |
| 调度状态 | `k_current`、`active_requests`、`requests_waiting`、`active_tokens`、`request_budget_tokens`、`queued_head_reservation_tokens` |

返回 `{"k_current": <int>, "reason": <str|null>, "feedback_window_valid": <bool|null>}`。只有窗口关闭时填写最后一项。有效窗口填 `true`，样本不足或指标无效填 `false`。每次 K 改变必须有原因。K 减少只影响后续准入，已经开始的请求照常完成。返回越界或抛出异常会使该轮审计失败。

B 可用经过开发集估算的软件组件给 A 提供增长表。矩阵 `components.task_gate.config` 可以传入增长表路径，或用 `components.task_gate.inputs` 将工厂参数名映射到文件引用。工具验证 SHA-256 后，将解析得到的绝对路径传入相应工厂参数。

## 日志与时间

- `trace.json` 固定版本、种子和按时间排序的任务清单。轨迹哈希对去除 `trace_sha256` 的 UTF-8 规范 JSON 计算 SHA-256。
- `task_events.jsonl` 包括 `run_start`、`task_arrival`、`task_start`、`task_terminal`、`run_end`。含预定 `arrival_s`、实际 `elapsed_s`、派生的 Unix `ts`、活跃数、状态与评分。任务闸门写决策和工作集更新。各进程在 `experiment.json` 共用同一个 Unix/单调时钟锚点，系统校时不会使同轮时间戳倒退。终态为 `completed`、`failed`、`timeout`、`rejected` 或 `cancelled`。
- `events.jsonl` 延续 Phase 1 格式。Phase 2 增加 `request_prepared`、`request_prepare_cancelled`、`request_cancelled`、`tool_cancelled` 等事件。请求准备写 `input_tokens`、`output_token_limit` 与 `count_ms`，实际字段以原始事件为准。
- 调度器 `scheduler.jsonl` 以原有五种 `X-*-ID` 请求头关联请求。Phase 2 附带 `X-Task-Type`。调度器行含实际开始时间、代理服务时间、状态码和已知取消原因，也记录 KV 估算、预算和反馈。前缀复用分母使用运行时可观测计数。
- 缺失指标用 `null`。有效的数值 0，例如未复用任何 token，可以保留。两种 token 预算与运行时 RSS/VRAM 是三个不同单位体系。
- `drain.json` / `drain-samples.jsonl` 记录 runner 退出后的代理和运行时状态。已发送 HTTP 请求收到任务取消信号后，服务端仍可能运行一段时间。

[最小接口替身](../tests/fixtures/phase2_policies.py)位于测试目录。对应命令只使用本地测试后端。

```bash
uv run pytest -q tests/test_phase2_open_loop.py tests/test_phase2_experiment.py tests/test_phase2_cancellation.py
```

## C 的输入

配置中引用文件使用 `{ path = "...", sha256 = "..." }`。路径相对 TOML 或传绝对路径。开发、测试清单是 JSON，保存 ID、任务类型及审计后的来源组标识。运行器从锁定数据集按 ID 加载问题、文档和评分，清单不用携带答案。

```json
{
  "partition": "development",
  "frozen": true,
  "tasks": [{"task_id": "<dataset-id>", "task_type": "gsm8k", "source_id": "<audited-source-group>"}]
}
```

`[split]` 引用 `development`、`test` 和 `audit`。审计 JSON 字段为 `approved`、`method`、`known_observed_task_ids`。测试启动前检查 ID、已观察题目、规范化问题和来源组交集。C 在审计中保存近似重复、来源归组、共享 HotpotQA 检索语料范围和历史本地日志调查结论。

`[selections]` 引用 `baseline`（D 的 GPU 开发集选择 JSON）与 `agentgate`（C 确认的参数 JSON）。C 的 JSON 应含 `status="frozen"`、`stage="tuning"`、非空 `reason`、`chosen` 和 `evidence` 文件引用。`chosen` 与已通过约束的 tuning 结果里的 `chosen` 对应。

`[components.task_gate]` 和 `[components.adaptive_k]` 各含 `kind="production"`、`factory`、`path`、`sha256` 和可选 `config`。正式运行检查模块工厂的源码路径、Git 跟踪状态与哈希。冻结配置、生产组件和增长表可随代码归档索引一并保存。

```bash
uv run python -m scripts.phase2_selection baselines --development work/phase2-development --output work/fifo-kv-selection.json
uv run python -m scripts.phase2_selection tuning --development work/phase2-development --tuning work/phase2-tuning --output work/agentgate-tuning-evidence.json
```

## 在正式开发数据上执行

先按 [AWS 准备](aws.md) 生成带 C 开发清单和来源审计引用的 spec。D 执行开发矩阵并交付 `phase2_selection baselines` 的输出及原始结果。C 的 tuning spec 保留开发的混合 light/queued 两档及其种子、重复、任务数和间隔，使用同一数据、模型、运行时和资源，添加 A/B 的生产组件与 `selections.baseline`。先生成计划并以 `phase2_aws_prepare record-approval` 记录已取得的同阶段授权，再运行：

```bash
uv run python -m scripts.phase2_experiment plan --stage tuning \
  --spec "$TUNING_SPEC" --plan work/tuning-plan.json
uv run python -m scripts.phase2_experiment run --stage tuning \
  --spec "$TUNING_SPEC" --plan work/tuning-plan.json --out "$TUNING_OUT" \
  --approval "$TUNING_APPROVAL" --llama-server "$SERVER" --model-file "$MODEL" --resume
uv run python -m scripts.phase2_selection tuning --development "$DEVELOPMENT_OUT" \
  --tuning "$TUNING_OUT" --output work/agentgate-tuning-evidence.json
```

C 将合格配置按上文冻结为 `selections.agentgate`，提交证据引用、正式测试清单和原因。最终 run 的 `--freeze` 绑定完整计划 SHA，恢复用同一冻结文件。团队群摘要见 [交接说明](handoff.md)。
