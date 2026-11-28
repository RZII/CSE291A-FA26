# Phase 1 与已发布 KV admission 验证

重算入口 `python -m scripts.phase2_history --plot` 只读访问原始运行与 Git 历史，生成 [195 轮原始日志索引及逐轮统计](historical/runs.csv)、[65 个条件的均值、样本标准差与合计](historical/conditions.csv)、[34 个早期 Mac 条件](historical/mac_conditions.csv) 和 [历史 AWS 图](historical/phase1_aws.pdf)。AWS 行附原目录或归档成员路径。Phase 1 正式结果有 129 轮短任务实验和 39 轮 LongQA；10 月 30 日的验证归档另有 9 轮代表条件、9 轮闭环开发选择和 9 轮闭环旧留出对照。每个 AWS 运行核对计划数、唯一 `task_start` 与唯一 `task_end`、相同任务集合、非负时长和 runner 退出码。 [仓库分析](../phase1/report.md) [验证报告](../docs/aws_validation_results.md)

正式 Phase 1 的主指标是 answered-task throughput。Phase 2 的主指标是 correct-task throughput，开环 makespan 从首个预定到达开始。历史闭环时长从 `task_start` 计算。下文答出吞吐分母为首个任务实际开始至最后任务终态，验证报告的答对吞吐另明确列出以 runner wall time 为分母的值。各条件的 p50/p95 先逐轮线性插值，再平均。重复使用同一批题有助于配对比较，独立题目数仍为 10 或 20。


## 正式报告与历史索引的边界

| 记录 | 轮数 | 任务执行 |
|---|---:|---:|
| 正式 Phase 1 短任务，43 条件 × 3 | 129 | 2,580 |
| 正式 Phase 1 LongQA，13 条件 × 3 | 39 | 780 |
| 10 月 30 日代表条件复现 | 9 | 180 |
| 旧闭环 LongQA 固定 K 开发选择 | 9 | 90 |
| 旧闭环 LongQA 留出对照，含 request KV admission | 9 | 180 |
| 历史 AWS agent 日志索引 | **195** | **3,810** |

正式 Phase 1 合计 **168 轮、3,360 次执行**。PDF §2 与附录 B 的另 **54 个传输微基准案例**在单独的 results.jsonl，未计入 agent 轮数。旧固定 K 选择是 FIFO 三个 K 的闭环选点。旧留出 9 轮中有 3 轮运行请求级 KV admission。各次代表条件复现是单独执行的同类条件。阶段复核使用 PDF SHA-256 `bcd064a34cc849747067fab1eae2be0507cfb187f40d9887254c859cd6bf5aff`。 [逐轮索引](historical/runs.csv) [原传输数据](../phase1/data/bench_transfer/results.jsonl)

Figure 1 左侧以短/混合回复的不同预算展示作答吞吐，右侧以 16 个闭环 LongQA agent 展示未作答比例。Table 1 对照 LongQA 保留策略，Table 2 给出阶段里程碑，Table 3 指向可复现工件，Table 4 描述任务和 token 规模，Table 5 区分静态 CPU placement 与单槽保存/加载测量。PDF 摘要对驱逐使用了较强的因果表述，解释采用 §6 的证据边界。长 prefill、较低的复用和排队共同出现，实验没有单独隔离驱逐。日志中的 context overflow 表示上下文或 KV 分配失败，不足以认定物理 GPU OOM。PDF 的手动 tiering、slot save/restore 和主动搬运属于历史候选。当前设计由最新 Phase 2 计划确定。

## 正式 AWS Phase 1

历史硬件为 `g6.2xlarge`/NVIDIA L4，模型 Qwen3-4B-Instruct-2507 Q8_0，llama.cpp build 11669 (`620d2225c`)，temperature 0、模型 seed 0、单请求上限 1,024 tokens。模型 SHA256 为 `260b5b5b6ad73e44df81a43ea1f5c11c37007b6bac18eb3cd2016e8667c19662`。短题为已用过的 10 GSM8K + 10 HotpotQA，长题为已用过的 20 LongQA。 [Phase 1 矩阵和原始目录说明](../phase1/README.md)

### 短题并发、工具等待与混合回复

基线并发对照使用 32,768-token GPU KV 池、4 slots、8192 MiB 主机缓存、3 秒工具等待。每个单元格为三轮平均答出任务/分钟，均为 60/60 作答且 51/60 正确。

| 请求 K | 2 agents | 4 agents | 8 agents | 8 agents 任务 p50/p95 (s) | 8 agents 请求队列 p95 (s) |
|---:|---:|---:|---:|---:|---:|
| 1 | 21.0 | 29.5 | 32.9 | 12.7 / 20.3 | 6.14 |
| 2 | 21.8 | 34.5 | 47.0 | 7.9 / 12.9 | 2.32 |
| 4 | 21.8 | 37.2 | 55.2 | 6.6 / 10.4 | 1.00 |

- K=2、4 agents 时，工具等待 0/1/3/10 秒对应 53.4/50.6/34.5/16.0 答出任务/分钟；p50 为 4.2/4.4/5.7/12.2 秒。可运行请求不足会限制增加 K 的收益。
- 相同配置下，短/混合/长回复对应 34.5/15.1/8.79 答出任务/分钟，总体 p95 为 9.76/26.66/40.16 秒。混合内部的短回复任务 p95 为 15.87 秒。输出 p95 从 80.6 升到混合的 483.8 token，说明对照改变的是生成负载。三组均 60/60 作答。混合回复耗时对照仅支持后续按长短任务分层统计的动机。
- 短题缓存对照默认/禁主机缓存/禁前缀复用为 34.53/36.44/35.02 答出任务/分钟，p50 为 5.71/5.43/5.85 秒。原报告将差距视为误差量级；缺少更大重复集以定量比较小幅差异。

证据为 `phase1/data/gpu` 中 A/D/E/F 条件的 `events.jsonl`、`scheduler.jsonl` 和 `experiment.json`。 [原条件表](../phase1/tables/baseline_conditions.csv)

### LongQA 预算与溢出/超时

16 agents、8 slots、自动主机缓存 8192 MiB、3 秒工具等待、每任务 600 秒，从三轮共 60 次任务执行汇总。单元格按 `作答 / 答对 / error / timeout` 排列；对应 error 的流内事件是 `context_overflow`。

| 请求 K | 32,768 tokens | 65,536 tokens | 98,304 tokens |
|---:|---:|---:|---:|
| 2 | 46 / 29 / 14 / 0 | 56 / 34 / 0 / 4 | 60 / 35 / 0 / 0 |
| 4 | 38 / 25 / 22 / 0 | 41 / 29 / 0 / 19 | 60 / 35 / 0 / 0 |
| 8 | 17 / 10 / 43 / 0 | 36 / 21 / 24 / 0 | 46 / 28 / 14 / 0 |

- K=4 时，65,536 → 98,304 tokens 使采样进程显存峰值从 13,668 增到 18,308 MiB；作答数从 41/60 到 60/60，runner 答对吞吐从 0.943 到 1.882 个/分。65,536 条件有 19 次超时且未观察到 pool-full 日志，在 98,304 条件全部作答。
- 原报告按 `llama.log` 得到 65,536 条件总 prefill 约 507 秒/轮，98,304 条件约 267 秒/轮。独立从成功返回时序的 `request_end` 重算分别为 493.67 和 267.64 秒/轮；前者受超时请求缺失终态影响，两个证据口径和覆盖范围分开保留。`request_end` 观察到 `prompt_n > 8192` 的 prefill 分别为 7.67 和 0.67 次/轮。`prompt_n` 包含新输入。现象与长前缀竞争后再次计算的解释一致，实验未独立隔离缓存替换、碎片和请求交错。
- 65,536/K=4 的默认缓存、禁主机缓存、禁前缀复用下，任务 p50 分别为 65.6、149.7、137.7 秒，60 次执行中的超时分别有 19、21、22 次。观察到的 token 加权缓存比例分别约 68.5%、27.6%、0。按原 `task_summary` 的跨步骤前缀长度估算，重算约 10.5 万、23.9 万、39.9 万 token/轮。原缓存与前缀开关的对照支持保留 llama.cpp 的内置机制。
- 65,536/K=4 的 0、3、10 秒工具延迟下，p50 为 69.4、65.6、69.1 秒；未作答分别为 17、19、16 次。较少的重复和结局波动使这一对照只能支持工具延迟影响比短题更不明显的观察。

证据为 `phase1/data/longctx` L1–L3 条件的原始日志。单槽 GPU 搬运微基准曾在 16,384-token 前缀观察 0.352 秒恢复与 5.122 秒预填充中位数，样本和运行条件与多任务不同。自动 host prompt cache、手动 slot 序列化和静态 CPU KV 放置为不同操作。 [LongQA 条件表](../phase1/tables/longctx_conditions.csv) [搬运微基准](../phase1/data/bench_transfer/results.jsonl)

## 早期 Mac

早期 MacBook Air 用 Apple Silicon 24 GB 统一内存和同一已报告模型/量化。32,768 tokens、8 agents 的 K=1/2/4 答出吞吐为 11.4/14.9/18.7 个/分，每个条件 2 次重复；它测量统一内存设备而非 L4。其缓存、吞吐和完成时间仍可用于说明部署差异，单独保存在 [Mac 条件表](historical/mac_conditions.csv)。历史文档和原日志在提交 `bfcfefd3bd8785a4f5c3ac1834bfefaef8a82008` 的 `archive/mac_phase1/`。 [Mac 分析](https://github.com/RZII/CSE291A-FA26/blob/bfcfefd3bd8785a4f5c3ac1834bfefaef8a82008/archive/mac_phase1/docs/phase1_analysis_v2.md)

## 10 月 30 日 AWS 复现和旧请求级 KV 验证

独立代表条件复现同一已报告 GPU、模型、版本和主要资源参数。短任务 32,768/K=2 三轮总计 60/60 作答、51/60 正确，LongQA 98,304/K=4 为 60/60 作答、35/60 正确。LongQA 65,536/K=4 为 43/60 作答、28/60 正确、5 次溢出、12 次超时。旧 65,536 同条件只有超时，此次同时出现两类失败。复现保持压力趋势，失败机制分布有变化。 [代表条件逐轮结果](../results/aws-validation-20261030/historical_comparison.json)

旧开发选择用 LongQA `0-9`，三轮合并答对吞吐（任务 makespan 分母）K=1/2/4 为 1.84429/1.82214/1.48150 个/分，作答 30/30、30/30、22/30。原选择按作答率、正确率、合并吞吐排序，K=1 与 K=2 前两项相同并以约 1.2% 的吞吐点估计破同。新混合开放环选择按另一个预先声明的规则运行。 [旧选择记录](../results/aws-validation-20261030/selection.json)

旧留出组为已观察过的 LongQA `20-39`，65,536 tokens，16 agents，8 slots。答对吞吐用各轮 runner wall time 后取平均，± 为样本标准差，p95 包含超时任务。

| 历史方案 | 作答 | 答对 | 超时 | 答对任务/分 | 全任务 p95 (s) |
|---|---:|---:|---:|---:|---:|
| FIFO K=4 | 56/60 | 25/60 | 4 | 0.901 ± 0.190 | 554.3 ± 41.1 |
| 开发所选 FIFO K=1 | 60/60 | 30/60 | 0 | 1.625 ± 0.070 | 357.5 ± 22.6 |
| KV admission K=4，headroom 0.90，margin 256 | 60/60 | 29/60 | 0 | 1.408 ± 0.055 | 404.0 ± 73.3 |

请求级预算改善了旧默认 FIFO K=4 的点估计，调优的 FIFO K=1 仍得分更高、答对吞吐更高、尾延迟更短。三种方案采样显存峰值均为 13,668 MiB；估算器 v2 的逻辑 KV 峰值则约为 64.0K、18.1K、53.6K。候选策略的 token 估算耗时均值为 145.0 ms，逐轮 p95 的均值约 1.17 s，包含运行期 API 观测等待。审核发现留出 FIFO K=4 有 3 条在途超时导致的请求删失。三次重复仍不足以断言稳定优势。 [原始验证索引](../results/aws-validation-20261030/README.md) [逐请求删失](../results/aws-validation-20261030/audit/requests.csv)

## 试点预算依据

同一历史验证内，每轮 runner wall time 为短 32K 32.886 ± 0.780 秒、LongQA 65K 603.574 ± 10.069 秒、LongQA 98K 372.370 ± 45.281 秒；独立留出三策略均值约 369.7–561.5 秒。历史 27 轮从实例启动至正常停止请求为 9,872.16 秒，按历史 `us-west-2` 单价 $0.9776/h 估算实例费 $2.68084。100 GiB 根盘停机后继续产生 EBS 费用。新的矩阵费用须另外计入计划到达间隔、任务 deadline、服务启动和排空，以及磁盘实际保留期。这些历史数只用于数量级估算，当前开环没有授权的 GPU 试点时间。 [历史成本记录](../results/aws-validation-20261030/provenance/cost-estimate.json)

## 可直接纳入英文报告的表述

On the L4, fixed request concurrency improved answered throughput for eight short-task agents, while tool stalls limited the gains with two agents. The long-document workload stressed the shared GPU KV pool. At request concurrency four, a 65,536-token pool produced 19 timeouts in 60 executions in the original Phase 1 and a mixture of 12 timeouts and five context-overflow errors in the separate AWS reproduction. The 98,304-token condition answered all 60 tasks in each measurement episode. Disabling context reuse increased median LongQA completion time under the 65,536-token setting. Together with the observed large prefills, this motivates limiting the working set of unfinished agents. These fixed-pool, closed-loop measurements leave cache replacement and runtime contention confounded.

In prior closed-loop LongQA, request-level reservation improved the point estimates over FIFO at concurrency four, while development-selected FIFO at concurrency one yielded a higher correctness-qualified throughput and a lower tail latency. A separately tuned, open-loop FIFO comparison is needed because request concurrency that suits a homogeneous closed-loop workload may behave differently under continuously arriving short and long tasks. These observations concern one model, one historical GPU environment and a small, repeatedly replayed task corpus.
