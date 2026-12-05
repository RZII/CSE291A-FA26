# Phase 2 C：开发/测试划分与来源审计

团队计划 §3 的交付：开发集和测试集清单、来源与泄漏审计。文件格式按 D 的 [接入说明](../role_d/integration.md)
"C 的输入"一节，D 的 planner（`scripts/phase2_plan.py::manifests`）可以直接读取。

**状态：草稿，`audit.json` 里 `approved=false`，D 的 planner 会拒绝。组里确认后再批准（见下文）。**

## 划分

| 类型 | 开发集 | 测试集 |
|---|---|---|
| GSM8K | 0–49（50 题） | 50–69（20 题，新抽） |
| HotpotQA | 0–49（50 题） | 50–69（20 题，新抽） |
| LongQA | 0–39（40 题） | 40–49（10 题） |

**为什么短任务的测试题是新抽的：** GSM8K 和 HotpotQA 原来的 0–49 题在 Phase 1 开发 agent 时都已经跑过并看过结果（1 号的本地日志；item 8 用 HotpotQA 全部 50 题比较过 prompt 和语料设置），所以计划里候选的 30–49 不是未见题。D 的 planner 也会拒绝任何出现在 `known_observed_task_ids` 里的测试题。因此原有 0–49 全部归入开发集，测试集改用 [`scripts/build_tasks.py`](../scripts/build_tasks.py) 用新 seed（`TEST_SEED=2`）从原始数据追加的 20+20 道新题。原来 50 行逐字节不变。新的 HotpotQA 题会避开所有已有题目用过的 Wikipedia 标题，它们的段落也加入共享检索语料（495 段增加到 695 段）。

## 审计结果（`audit.json`）

- **已观察过的题** = 开发集的 140 题，一题不多一题不少。扫描范围是 6 个 GitHub 分支的 `logs/ phase1/ results/ experiments/ role_b/ role_d/`（包括打包的 `raw-logs.tar.gz`），以及 1 号本地的 `logs/ work/`。测试集 0 题被观察过。
- **来源组**：共享任何一个 Wikipedia 标题（HotpotQA 的 supporting titles、LongQA 文档里的段落标题）的题归为一组，GSM8K 每题单独一组。结果是 190 题各自成组，跨题没有共享标题，开发集和测试集的来源组交集为 0。
- **题目**：开发集和测试集之间没有相同的规范化题目。词集 Jaccard 最高的一对只有 0.31，没有近似重复。
- **HotpotQA 共享检索语料**：所有 HotpotQA 题搜的是同一个语料，开发题的 agent 能搜到测试题的段落。这是检索环境，不是题目来源。Phase 2 调的是调度器参数，不是模型；开发集和测试集用同一个语料，任务难度才不会在两者之间变化。
- **局限**：队友没上传到 GitHub 的本地日志查不到，需要组里确认。曝光检测只认日志里出现的题号，以及实验 TOML 里写的题目范围。来源分组只认完全相同的标题。LongQA 测试集只有 10 题。

## 复现和验证

```bash
uv run --group build python scripts/build_tasks.py gsm8k hotpotqa   # 重建数据，git diff data/ 应为空
uv run python -m scripts.phase2_c_split                              # 重建三份清单，git diff role_c/ 应为空
uv run pytest -q tests/test_phase2_c_split.py tests/test_tasks.py
```

## 批准和交给 D

组里确认划分后运行下面的命令，然后提交 `role_c/audit.json`：

```bash
uv run python -m scripts.phase2_c_split --approve "<确认人>"
```

D 的 spec（放在 `experiments/` 下的 TOML，路径相对 TOML 所在目录）引用方式：

```toml
[split]
development = { path = "../role_c/development.json", sha256 = "<sha256>" }
test = { path = "../role_c/test.json", sha256 = "<sha256>" }
audit = { path = "../role_c/audit.json", sha256 = "<sha256>" }
```

sha256 用 `shasum -a 256 role_c/*.json` 取。批准会改变 `audit.json` 的哈希，所以要用批准后的值。

**注意：** 数据文件变了（GSM8K/HotpotQA 各 70 行，语料 695 段）。之后所有 Phase 2 运行都要用这个分支的 `data/`；之前的试点结果（D 的 3 题、B 的 14 题）是在旧数据哈希下跑的，只作工程验证。

# Phase 2 C-2：调参准备

团队计划 §6、§8 成员 C 第 2 项：6 组参数、记录表、用模拟结果检查选择规则。**真实调参还没跑**，要等 A/B 接入 D 的运行工具、D 交出开发集基线、组里批准 GPU 预算。

## 负载规模（`experiments/phase2_c_workload.toml`）

按计划的规模冻结：短任务 10+10、长任务 10、混合 5+5+10（每轮 20 题）。D 的固定 K 基线和 C 的调参必须重放同一条混合轨迹（`phase2_selection` 会比对），所以两者共用这个文件：

- 开发阶段：这个文件加上批准后的 `[split]`，共 6 个场景 × 9 个配置 × 3 轮 = 162 轮，其中混合 54 轮。
- 调参阶段：复制这个文件，删掉 4 个短/长场景。`seed`、`order_seed`、`repeats` 和 KV 网格必须原样保留：轨迹由 seed 决定，D 选出的 KV 设置也要在同一个网格里，否则 D 的工具会拒绝。然后加上 `[split]`、D 的基线选择、A/B 组件和运行时 pins。测试会按这个做法生成调参矩阵，并确认它的轨迹和开发阶段逐个相同。

为什么不用 D 试点的 8 题：自适应 K 每 20 个请求终态算一个窗口，连续两个有效窗口才调一次 K。B 的 AWS 试点（14 题共 89 个请求）中，长任务平均约 8 个请求，短任务约 2–2.5 个。按这个比例，8 题每轮约 41 个请求，只够约 2 个窗口，要调的阈值几乎测不出差别；20 题约 100 个请求，约 5 个窗口。这还是上限：只有长任务样本足够的窗口才算有效，B 的试点 4 个窗口里只有 2 个有效。另外每轮 10 道长任务、3 轮共 30 道时，长任务超时率以 3.3pp 为一档，"+5pp" 就是 30 道里最多多超时 1 道；8 题时一档是 8.3pp，等于一道都不能多。

到达间隔暂用 D 的候选值，要在 D 的代表轮上重新校准：间隔不变而题数变多，到达率不变，但 queued 下的过载时间更长，排队和超时都会增加。

## 6 组参数和选择规则

参数网格和规则都是 D 实现的（`scripts/phase2_plan.py::profiles_for`、`scripts/phase2_selection.py::check_candidates`），C 只检查它们和计划一致：

| 组 | 工作集上限 | 阈值 低/高 |
|---|---:|---|
| agentgate-b32768-r1 / -r2 | 32,768 | 0.40/0.70 、0.60/0.85 |
| agentgate-b49152-r1 / -r2 | 49,152 | 同上 |
| agentgate-b65536-r1 / -r2 | 65,536 | 同上 |

所有组的初始 K 都是 2，在 1–4 之间调整，窗口为 20 个请求，请求级预算沿用 D 选出的 KV 设置。并列时按上表的顺序取（先比上限，再比低阈值）。

短任务 p95 按计划原文计算：每轮先算 p95，再取 3 轮平均。D 用线性插值，位置是 (n−1)×0.95。每轮 10 道短任务时位置是 8.55，p95 落在第二大值和最大值之间（例如 10, 20, …, 100 的 p95 是 95.5），实际上就是"最慢的短任务不能慢太多"。成功的短任务不超过 21 道时都是这样。

## 记录表（`scripts/phase2_c_table.py`）

输入是 D 的两份选择证据，输出 `tuning_table.md`（每档到达率一张表，每格写成"3 轮均值 [每轮值]"，最后一列是与基线的差值和是否达标）和 `tuning_table.csv`（每轮一行原始值）。达标与否和最终选择都直接取自 D 的 `check_candidates`，表格只负责展示。

```bash
uv run python -m scripts.phase2_c_table --baseline <D 基线证据.json> --tuning <调参证据.json> --out role_c/tuning
```

## 估算成本（未校准）

按 $0.98/h、50 GiB gp3、每轮间隔 10 秒、每次会话 20 分钟准备来算。每轮耗时是推测值，要用 D 的代表轮替换：

- 混合 light 15–21 分钟（最后一题在 855 秒到达）。
- 混合 queued 8–18 分钟（D 估 8 题要 3–7 分钟，乘以 2.5）。
- 短任务 light 2–4 分钟、queued 1–3 分钟。
- 长任务 light 12–16 分钟、queued 8–14 分钟。

| 部分 | 轮数 | 实例时间 | 费用 |
|---|---:|---:|---:|
| D 开发集混合基线 | 54 | 10.8–18.0 h | $10.7–17.8 |
| C 调参 | 36 | 7.3–12.1 h | $7.2–12.0 |
| D 开发集短、长场景（如果跑） | 108 | 11.0–17.3 h | $10.8–17.0 |

D 的基线加 C 的调参约 18–30 h、$18–30，是 8 题规模的 2–2.5 倍，在 $200 额度以内。D 的工具一次只能估一个"场景 × 到达率"，因为 light 和 queued 的每轮耗时不同。表里每一行是两条命令的结果相加，再加一次 20 分钟准备时间。估算用 `pilot` 阶段，它的作业数和开发阶段相同，而且不需要批准清单。例如混合 light 取下限：

```bash
uv run python -m scripts.phase2_experiment estimate --spec experiments/phase2_c_workload.toml --stage pilot --mix mixed --arrival-rate light --minutes-per-run 15 --instance-hourly-usd 0.98 --ebs-gib 50 --ebs-monthly-usd-per-gib 0.08
```

## 验证（只用模拟数据）

```bash
uv run pytest -q tests/test_phase2_c_tuning.py
uv run python -m scripts.phase2_c_table --mock --out "$TMPDIR/c2-mock" && cat "$TMPDIR/c2-mock/tuning_table.md"
```

测试检查四件事：

- 负载文件能被 D 的开发阶段接受，生成 162 轮，混合轨迹的 20 题全部来自开发集，light 和 queued 用同一批题。
- 按上面的做法从负载文件派生调参 spec 后，D 的工具生成 36 轮，正好是计划里的 6 组，轨迹和开发阶段逐个相同。
- §6.3 规则的边界：多 1 道长任务超时通过、多 2 道不通过；p95 正好 ×1.10 通过；少答对 1 题即使更快也不通过；某轮短任务全部失败时判为缺失、不通过；必须两档到达率都通过；并列按顺序取；两档等权平均。
- 记录表和 D 的判定一致：选中标记只在选中的那一行，每个 ✓/✗ 都对应 D 的检查结果，每张表都有基线对照行。

模拟数据只用来检查流程，不能用来确定参数。
