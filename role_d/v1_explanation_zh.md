# D Version 1 · 从一道题到一行实验结果

## 先记住两个队列

**任务队列**里是一整道题。开始一个任务之后，它可能多次问模型，也可能停下来等搜索、Python 或文档工具。**请求队列**里是某个任务的其中一次模型调用。任务等工具的时候还活着，但这段时间通常不占模型请求名额。因此，请求并发 K、活跃任务上限、llama.cpp 的 slots 是不同的量。小试的 K 为 2、slots 为 8，两层上限分别配置。

| 术语 | 在本项目里是什么 |
|---|---|
| Open-loop（开放环） | 按预定时间提交任务。前一题仍在运行，后面的题也能到达。保留实际到达时间用于核对。 |
| FIFO | 先入请求队列的先由调度 worker 取出，最多 K 个 worker 同时处理。先开始的请求可能更晚结束。 |
| 请求级 KV admission | 保留 FIFO 顺序和固定 K，再检查这一次模型请求是否放得进逻辑 token 预算。计算用已渲染输入 token、输出上限和余量。输入计数失败或单个请求超额时，可在没有活跃请求的情况下单独放行并记原因。 |
| KV pool | GPU 上供 llama.cpp 存储注意力 K/V 的共享容量。65,536 是 token 容量。本次启动日志确认约 9,216 MiB 的 CUDA KV 池。调度器的预留是逻辑估算，真实驻留、复用和碎片由 llama.cpp 管理。 |
| Host prompt cache | llama.cpp 在主机 RAM 侧自动保留可复用的提示状态。8 GiB 是配置容量。D 记录采样和复用指标；小试未做手动搬运。 |
| Makespan | 从首个**预定到达**到最后一个任务终态的跨度。服务启动与排空计入整轮墙钟，组会指标把它们与任务 makespan 区分。 |
| Goodput | 答对的任务数除以任务 makespan。作答吞吐只数有答案的题；错误答案可以进入作答吞吐，但不增加 goodput。 |

## 代码走一遍

1. **制定到达轨迹。** [phase2_plan.py](../scripts/phase2_plan.py) 的 `make_design()` 生成实验组合。 [arrival_trace.py](../agent/arrival_trace.py) 的 `ArrivalTrace` 固定任务 ID、类型、到达偏移和种子，读取时验证哈希。同一条件的策略使用同一轨迹。
2. **进入任务队列。** [open_loop.py](../agent/open_loop.py) 的 `run_open_loop()` 按单调时钟入队。`dispatch()` 检查活跃任务上限，也可让 A 的 gate 决定队首任务能否开始。`deadline()` 用预定到达加任务超时；排队和执行都消耗这段时间。结束、拒绝、失败、超时或取消都归入终态。中断会留诊断记录，不当成完成轮次。
3. **发一次或多次模型请求。** [runner.py](../agent/runner.py) 的 `run_task()` 调用 [loop.py](../agent/loop.py) 的 `run_agent()`。它用 [client.py](../agent/client.py) 的 `LLMClient.chat()` 把聊天消息和工具配置交给代理。如果模型发出工具调用，`run_tool()` 执行后把结果加回上下文，agent 再请求模型。
4. **按请求准入。** [scheduler.py](../scheduler.py) 的 `AgentRequestHandler.do_POST()` 接收、校验和排队。`scheduler_worker()` 走 FIFO 或 `KVAdmission.admit()`。KV 策略经 `estimate_reservation()` 调用 llama.cpp 原生输入计数。`stream_model()` 转发到 llama.cpp；request 结束后 `KVAdmission.release()` 释放预留。小试 KV 的软预算为 `floor(65,536 × 0.90) = 58,982` tokens，另有每请求 256-token 估算余量。
5. **评分、排空和重算。** `run_task()` 用 [tasks.py](../agent/tasks.py) 的 `grade()` 评分。任务终态、agent 事件和 scheduler 事件分别记入 `task_events.jsonl`、`events.jsonl`、`scheduler.jsonl`。[run_experiment.py](../scripts/run_experiment.py) 的 `drain_backend()` 在 runner 退出后核验代理和后端都没有剩余工作。[phase2_metrics.py](../scripts/phase2_metrics.py) 的 `analyze_run()` / `compare_runs()` 读原始证据，核对配对、终态、评分、排队、资源采样和吞吐。

## 一个完整例子

真实 FIFO 小试中，LongQA 在 0 秒到达，HotpotQA 在 3 秒到达，GSM8K 在 6 秒到达。GSM8K 约 6.003 秒就记录为开始，LongQA 仍未结束。这就是开放环和独立活跃任务的直接例子。GSM8K 的 agent 发送请求，得到工具调用，运行 Python 后再次问模型；两次请求各自排队和结算，工具等待时间也单独记录。GSM8K 约在第 11.48 秒结束并答对。LongQA 最后结束，总 makespan 为 62.34 秒。三题都作答，但只有一题答对，所以作答吞吐约为 `3 / 62.34 = 0.04812` 题/秒，goodput 约为 `1 / 62.34 = 0.01604` 题/秒。 [真实 Pilot 数据](validation/v1-pilot-summary.csv)

设想一个**教学例子**。在 KV 模式里，已经有一个约 40,000-token 的请求在途，队首还需 25,000 tokens。即便 K=2 仍留一个名额，65,000 超过软预算 58,982，队首也要等预留释放。这解释了机制。真实三题小试里的 20 次 KV 请求均为 `within_budget`，未观察到这种预算等待场景。

## D 跟 A、B、C 的区别

- **D** 让同一工作负载和后端可复跑，提供固定 K 的 FIFO 与请求级 KV 基线，并把任务、请求、正确率和内存证据对上。
- **A** 决定一个**新任务**能否开始。它看活跃任务的工作集，任务等工具时仍保留其状态。接口是 `try_admit`、`observe`、`release`。
- **B** 决定之后可以并行多少个**模型请求**。它通过 `on_request_end` 使用运行时反馈和窗口规则调整 K。降低 K 影响后续准入。
- **C** 确认哪些题可用于选参数，哪些给最终测试，并交付冻结清单、来源审计和参数证据。D 在 C 的开发清单上选基线。 [完整接入约定](integration.md)

## 组会可能会问

**“KV 轮少了 14 秒，可以说 KV 策略更快吗？”**

不能由这组数据得出。任务 makespan 为 62.34 和 62.19 秒，差异主要出现在含启动和清理的整轮墙钟。两组各一次、各答对一题。可报告工程验收通过，正式比较要有重复和负载覆盖。

**“两组 GPU 峰值一样，KV 准入是不是没生效？”**

KV 组的 20 条请求都记录了预算准入，且都在预算内。启动时已分配共享 KV 池，取样峰值相同与准入生效可以并存。要知道压力下它会不会有帮助，需要预算真正约束并发的场景。

**“为什么要两个吞吐口径？”**

有回答不保证答对。若只报作答吞吐，错误答案也算有效成果。我们保留两者，并同时看失败、超时、长短任务排队和延迟，避免把少做难题误判成进步。

**“什么东西挡着下一阶段？”**

54 轮正式基线首先需要 C 冻结开发集及来源审计，并批准 GPU 时段。A/B 的生产实现供后续 AgentGate 调参、消融和正式四组用。小试没有触及冻结测试集。 [正式实验计划](v1_team_review.md)
