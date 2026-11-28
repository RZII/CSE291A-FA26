# Phase 2 成员 D 仓库审计

审计日期为 2026 年 11 月 27 日（洛杉矶）。开发基点为 `origin/main` 的 `6844e8b791c1debe7a5941eedba934968f4470bd`。工作区原有 `CSE291A-FA26-main/` 是含本地日志的源码快照，没有 Git 元数据。D 在单独克隆的 `CSE291A-FA26-role-d/` 上建立 `phase2-role-d`，初始工作树干净。

| 已核对分支与提交 | 内容 |
|---|---|
| `origin/main`，`6844e8b` | 包含 Phase 1 正式 AWS 数据和 `34c05b8` 的 AWS 复现运行手册、验证档案及工具 |
| `origin/phase1-real-tasks`，`bfcfefd3bd8785a4f5c3ac1834bfefaef8a82008` | Phase 1 原始 AWS 数据、报告和 Mac 历史归档。合入主线的 `fb7d5b8` 移除了 Mac 副本 |
| `origin/yijun/aws-reproduction`，`34c05b8` | 已合并的复现与闭环留出验证；与主线在检查的核心代码目录中的差异是主线增加的工具说明 |
| `b42dcb5` | 增加请求级 `KVAdmission`、资源受控的 AWS 验证以及对应测试 |

直接用于证据和配置对照的团队 PDF 是本任务附件 `phase2_team_plan.pdf`，SHA256 为 `b01675f0e8970f428aa3bd2b60eac4c5dba72204ec41dd2f44694d8fab6ce31a`。第 3、4、6、7、8、9 节分别给出数据审计、开发对照、调参、正式实验和分工约束。课程规定最终报告的版式，团队讨论稿列出试点参数及待冻结条件。已核对各本地及远程分支快照中的策划文件名，当前主线没有 `phase2_team_proposal.md`。 [课程项目要求](https://cseweb.ucsd.edu/~yiying/cse291a-fall26/project/)

## 代码和已有工具

| 入口 | 基点已有行为 | D 接入点 |
|---|---|---|
| [`agent/runner.py`](../agent/runner.py)、[`loop.py`](../agent/loop.py)、[`tasks.py`](../agent/tasks.py)、[`config.py`](../agent/config.py) | `run_batch` 中每个 agent 完成一题再领取下一题；`run_task` 调用工具、模型和既有评分，任务超时从实际开始算 | 保留闭环路径。开放环重放计划时间，从计划到达扣减超时预算；对照复用真实任务与评分 |
| [`agent/events.py`](../agent/events.py)、[`client.py`](../agent/client.py) | 以 `run_id`、`task_id`、`agent_id`、`request_id`、`step` 关联事件与 HTTP 头；客户端解析流内错误 | 补充开放环事件和取消边界。在历史运行中，HTTP 200 可包含 `context_overflow` |
| [`scheduler.py`](../scheduler.py)、[`test_memory_admission.py`](../tests/test_memory_admission.py) | FIFO 和 `--policy kv-admission`；已有 `--kv-budget`、`--kv-margin-tokens`、`--kv-headroom`。对已渲染对话做 token 估计并预留 in-flight token；有超大请求单独准入 | Group 1/2 保持既有请求机制。工作集任务闸门取 A 的实现，运行反馈调 K 取 B 的实现；两层预算分别记录 |
| [`scripts/run_experiment.py`](../scripts/run_experiment.py)、[`sample_memory.py`](../scripts/sample_memory.py)、[`sample_gpu.py`](../scripts/sample_gpu.py) | TOML 矩阵、llama.cpp 和 scheduler 生命周期、采样与工件。已有的闭环跳过条件依赖结构检查和历史参数 | 复用启动、资源采集与清理；正式矩阵还需轨迹哈希、成对配置及终态检查 |
| [`analyze.py`](../scripts/analyze.py)、[`task_summary.py`](../scripts/task_summary.py)、[`check_events.py`](../scripts/check_events.py)、[`stats.py`](../scripts/stats.py)、[`plot.py`](../scripts/plot.py)、[`cache_transfers.py`](../scripts/cache_transfers.py)、[`compare_runs.py`](../scripts/compare_runs.py) | 闭环汇总、请求关联、缓存日志解析、图和运行比较。旧 `analyze` 会在历史运行内写 `task_summary.jsonl` | 用独立开放环统计从计划轨迹建立分母；历史重算用只读入口 |
| [`experiments/phase1.toml`](../experiments/phase1.toml)、[`gpu.toml`](../experiments/gpu.toml)、[`longctx.toml`](../experiments/longctx.toml) | 早期 Mac、正式 AWS 短任务和正式 AWS LongQA 矩阵 | 仅用于历史证据和试点设计 |
| [`experiments/phase2_dev.toml`](../experiments/phase2_dev.toml)、[`docs/aws_validation_results.md`](../docs/aws_validation_results.md)、[`docs/aws_runbook.md`](../docs/aws_runbook.md)、[`results/aws-validation-20261030`](../results/aws-validation-20261030/README.md) | 上一轮闭环 LongQA 调 K、冻结留出集、复现配置与真实运行证据 | 旧规则与本次混合两到达率规则分别保留 |

## 口径冲突和处理

- Phase 1 短任务在 32,768-token 池、不同 agent 数下运行，LongQA 在 16 agents 和 32,768/65,536/98,304-token 池下运行。团队 PDF §4.2 的 65,536 tokens、8 slots、8192 MiB host cache 和 3 秒额外工具延迟是统一的试点候选。只有同一套硬件、实际配置与固定轨迹的新运行可以进入 Phase 2 对照。
- 旧开发集的 K=1 来自 `longqa:0-9` 闭环吞吐选点。当前规则在混合开放环开发负载上分别对轻载和排队负载取平均答对吞吐，再以平均超时数和 K 打破并列。旧 `selection.json` 保持原状。
- Phase 1 的旧采样对 `/slots.n_prompt_tokens` 另加 `n_decoded`，重复计入生成 token；AWS 复现已记为 `slots.n_prompt_tokens.v2`。保留估算器标识，物理 GPU 峰值单独取进程采样。llama.cpp 在启动时分配 KV 缓冲区，逻辑占用变化可以与显存持平并存。
- 归档 27 轮有 450 个匹配任务终态。3036 个已发送请求中 3034 个有 scheduler 行，15 个在途请求随任务超时删失。任务终态仍可用于任务级汇总，对请求缺口按删失和覆盖率报告。
- Phase 1 的混合回复给既有短上下文任务变更输出提示，Phase 2 的混合负载交错 GSM8K、HotpotQA 和 LongQA；两个维度分别记录。Phase 1 吞吐的起点为首个已开始任务，新开放环吞吐的起点是首个预定到达。
- `scripts/analyze.py` 用已配对的请求时序估计重算前缀。`prompt_n` 还含新 prompt token。大 prefill 时间、命中观察、逻辑工作集和物理显存各自有独立证据边界。

## 已知开发任务和留出边界

正式短任务实验已经运行 `gsm8k:0-9` 与 `hotpotqa:0-9`，正式长任务运行 `longqa:0-19`，其中 `longqa:0-9` 也用于旧 KV 开发。这些是团队 PDF §3.1 允许用于开发试点的已暴露范围。旧 `longqa:20-39` 留出结果已公开，当前观察仅用于读取历史已发布日志。本次试点使用前述明确的历史开发范围。`longqa:40-49` 与 PDF 的其他候选测试范围仍待 C 审计。C 的审计需涵盖题目规范化、相同源文档、HotpotQA 共享检索语料及团队未跟踪日志；这里的代码审计不产生冻结清单。

归档本地执行 `sha256sum -c raw-logs.tar.gz.sha256` 通过。历史统计、数值复核及成本依据见 [Phase 1 回顾](phase1_review.md)。

## 阶段交付复审 · 2026 年 11 月 27 日

补收的 团队内部正式 Phase 1 PDF 已逐页核对正文、Figure 1、Table 1–5 和附录 A–C。其旧 Phase 2 候选仅用于交代研究演进。正式 Phase 1 与后续历史 AWS 验证的轮数、作答、正确和超时分别核对。 [对照明细](phase1_review.md)

| 审查项 | 证据与结论 |
|---|---|
| 预定到达、deadline、终态 | `agent/open_loop.py` 用单调时钟按轨迹入队，deadline 从其预定到达加任务上限计算。独立到达、等待超时、运行超时、取消、多/漏终态的测试继续通过。 |
| 取消和残留工作 | 客户端取消仍可有后台工作；调度器结合 slots/metrics 做排空，缺少可验证 idle 会使真实运行无效。回环测试分别观测未排空和已排空。 |
| 配对、K、公平与缺失 | 矩阵共享 trace SHA 和运行环境，K 是请求上限，task gate 约束在途和等待工具的任务。重计提供作答、答对、完成、失败率和长短任务等待/超时/p95，缺失物理与 runtime 采样保留 null。补齐了开环 `answered_per_s`。 |
| 正式冻结和泄漏 | 启动校验 manifest 哈希、来源组/题目重叠、历史已观测任务、GPU、组件和授权。近似重复及数据来源范围依赖 C 审计。恢复遇到同一计划但不同 freeze 时阻止混用并保留原轮次状态。 |
| GPU 和旧入口 | build 11669 的历史 startup 日志成功通过 65,536 tokens / 8 slots / CUDA KV / 8192 MiB cache / Q8_0 校验。启动前后统一匹配版本输出的 Git 缩写。真实 open-loop GPU、采样和运行时待获批试点。legacy 矩阵和 ABC API 保留。 |

旧 108/2 测试记录与八轮/24 终态夹具证据使用原工件。更新后针对性测试 13 项通过，完整回归 111 项通过、2 项真实服务用例跳过。重算原八轮的跨组审计通过，未新跑历史 Phase 1 或夹具矩阵。
