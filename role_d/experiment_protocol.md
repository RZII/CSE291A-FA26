# Phase 2 实验协议

[真实 AWS 三题试点与分阶段预算](aws.md)覆盖代码部署、pin 装配、FIFO/KV 走通、结果下载和停止。Phase 1 报告的手动 KV tiering 与 slot 搬运为历史候选；最新团队计划是任务工作集准入、请求级 KV 准入和 Adaptive K，沿用 llama.cpp 自动主机缓存。

## 本地联调

```bash
uv sync --locked --group analysis
uv run python -m scripts.phase2_experiment plan --stage smoke \
  --spec experiments/phase2_role_d_smoke.toml --plan work/smoke-plan.json
uv run python -m scripts.phase2_experiment run --stage smoke \
  --spec experiments/phase2_role_d_smoke.toml --plan work/smoke-plan.json --out work/smoke
uv run python -m scripts.phase2_plot --output-dir work/smoke-figures work/smoke/runs/*/attempt-*
```

每轮在独立 attempt 目录记录实际参数、原始事件、采样和审计。重跑使用 `--resume`。它先对已有已完成尝试复算和审计，将无效或中断记录保留在原目录，再为需要恢复的作业创建新目录。绘图或导出指定每个作业唯一、已通过审计的尝试目录。以前有失败记录时使用 `matrix-state.json` 中的 `attempt` 路径选取数据。

## 候选矩阵与小规模试点

```bash
uv run python -m scripts.phase2_experiment plan --stage pilot \
  --spec experiments/phase2_role_d_pilot.toml --plan work/phase2-pilot-plan.json
uv run python -m scripts.phase2_experiment plan --stage pilot \
  --spec experiments/phase2_role_d_pilot.toml --group fifo --mix mixed \
  --arrival-rate light --arrival-rate queued
```

`plan` 是 dry-run，输出 ID 和可保存的配对轨迹，无需运行服务器。候选全矩阵有 189 轮，其中混合 FIFO 选 K 条件有 18 轮。先在已授权 GPU 环境用 `--job JOB_ID` 跑少量历史开发任务，测量整轮成本与队列等待，再调整到达率、负载规模和超时。候选数值来自团队讨论稿与 D 的试点设置。预算以团队批准后的矩阵和实测整轮时长为准。

- 使用 g6.2xlarge/L4 运行，优先沿用构建 11669、Qwen3-4B-Instruct-2507 Q8_0、65536 shared GPU KV tokens、8 slots、8192 MiB 自动主机缓存与前缀复用。
- 并发在途请求上限 K、已开始 Agent 数上限、入口等待队列和请求队列分别记录。默认相同的工具延迟、16 步上限、1024 输出上限、temperature 0、模型 seed 和评分方式。现有输出或评分逻辑直接通过原 Agent 执行。
- 每轮启动新服务进程，模型请求测量前没有模型预热。索引准备、服务启动和空闲资源样本分别记录。操作系统文件页仍可能跨轮变热，模型进程重启只清空服务进程内的槽和自动主机缓存。每个混合比例在不同到达率重放同一顺序，只改变时间间隔。重复轮次重放同一批题，运行顺序用独立种子打乱。
- 所有策略使用同一个运行时输入计数探针收集日志。请求级 KV 准入沿用已有的独立估算流程。计数 RPC、闸门计算、反馈和适用的请求准入开销分别报告。在最终结果中把额外测量成本与被比较策略开销一并解释。
- 正式 Phase 1 的作答吞吐采用闭环任务 makespan。Phase 2 并列导出作答、完成和答对吞吐，主选择指标使用答对吞吐。统一从预定到达计时。分母从第一个预定到达到最后一个终态。导出还给出以最后一次到达加统一任务截止为终点的固定观察窗吞吐，用于核对提前失败导致的分母缩短。并列发生时按轨迹顺序尝试入队。记录队列满拒绝、等待超时、已开始超时、取消和未排空请求。后台排空在吞吐分母之外单列，不删除任务终态。
- Group 1 是 FIFO 和开发集选出的固定 K。Group 2 独立选择现有 KV 策略的 K 与请求预算。Group 3 与 Group 2 保持同一固定 K 和请求预算，加入 A 闸门。Group 4 复用相同请求预算和已冻结工作集预算，引入 B 的窗口反馈。Group 3 与 4 的初始 K 若有差异，报告归因时写明。
- C 的主调参候选为 3 个工作集预算与 2 套阈值，混合轻负载/有排队两个条件，默认 36 轮。C 依据两档到达率分别检查答对数、长任务超时率和短任务成功者 p95，然后比较合格配置的答对吞吐。
- 最终 GPU 数据和本地 TEST FIXTURE 数据分别导出。分析同时报告正确任务吞吐、失败、短长任务尾延迟和有效反馈窗口。组内按轮展示变异。

## GPU 配置与启动前文件

从候选 TOML 复制独立配置，按 [接入说明](integration.md)填写阶段所需的 C 清单、A/B 接口和选择文件。各阶段共享资源及 Agent 配置需要与开发集一致。调参矩阵仅保留混合轻负载和有排队两个场景。

`[pins]` 至少含 `project_commit`、完整的 `llama_commit`、`model_sha256`、`server_sha256`、`cmake_cache` 文件引用、`runtime_artifacts` 文件引用数组、`gpu_name`、`gpu_memory_mib`、`driver_version`、DMI `machine_class`、`image_id`。运行时记录 CMake 选项、系统、硬件和实际服务启动参数。使用已部署的本地 GGUF。运行入口仅连接本机且没有云端开机、关机或计费 API。

在团队认可成本后保存 `approval.json`，字段 `approved_by`、`stage`、`design_sha256`、`output_dir`（运行主机绝对路径）、`expires_unix_s`、`max_runtime_s`，可提供 `instance_hourly_usd` 记录每轮费用。预算以整轮和保留的历史尝试计入。到期前留出启动、任务截止和清理时间。团队同意与云主机使用权限由授权人提供。

正式测试另需 `freeze.json`，含 `frozen=true`、`approved_by`、`design_sha256` 和 `frozen_unix_s`。冻结矩阵包含任务清单和轨迹、四组参数、随机顺序、环境与代码版本。运行前同时验证所有四组的实现，单轮过滤可用于恢复。拿到 C 冻结结果后执行：

```bash
uv run python -m scripts.phase2_experiment plan --stage final --spec "$FINAL_SPEC" --plan work/final-plan.json
uv run python -m scripts.phase2_experiment run --stage final --spec "$FINAL_SPEC" --plan work/final-plan.json \
  --freeze "$FINAL_FREEZE" --approval "$GPU_APPROVAL" --llama-server "$LLAMA_SERVER" --model-file "$MODEL_GGUF" \
  --out "$FINAL_RESULTS" --resume
```

## 成本测算

```bash
uv run python -m scripts.phase2_experiment estimate --stage pilot --spec experiments/phase2_role_d_pilot.toml \
  --minutes-per-run 10 --instance-hourly-usd 0.9776 --ebs-gib 100 --ebs-monthly-usd-per-gib 0.08 \
  --settling-and-setup-minutes 15 --retention-hours 24
```

假设 10 分钟/轮（包括服务启动与排空）、轮间冷却 10 秒、额外准备 15 分钟，候选 189 轮将用 **32.27 实例小时、约 $31.55 计算费和 $0.63 EBS 费**，合计约 **$32.17**。EBS 示例包含 24 小时停机后保留，IPv4、额外 EBS 性能和快照另计。10 分钟是参考过去同 GPU 的 65536-token 闭环 LongQA 运行取的情景参数，正式填报之前用本阶段真实小试点替换。历史实例单价也需在获批前复核。 [历史计费证据](../results/aws-validation-20261030/provenance/cost-estimate.json) [AWS EBS 定价](https://aws.amazon.com/ebs/pricing/)

同一情景假设下，单独跑 18 轮混合 FIFO sweep 约需 3.30 实例小时、$3.22 计算费与 $0.30 EBS 费。用同一个 `estimate` 命令加上 `--group fifo --mix mixed --arrival-rate light --arrival-rate queued` 可重算。正式调参和测试成本按批准后的各阶段 TOML 分别计算。
