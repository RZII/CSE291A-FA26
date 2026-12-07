# Phase 2 C：开发/测试划分与来源审计

团队计划 §3 的交付：开发集和测试集清单、来源与泄漏审计。文件格式按 D 的 [接入说明](../role_d/integration.md)
"C 的输入"一节，D 的 planner（`scripts/phase2_plan.py::manifests`）可以直接读取。

**状态：已批准。** 2026-12-06 组里确认后记录，`audit.json` 里 `approved=true`、`approved_by="Hanxiang (team confirmed)"`。D 的 planner 可以直接读取。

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
uv run python -m scripts.phase2_c_split --out "$TMPDIR/c1-check"  # 重新审计到临时目录
cmp role_c/development.json "$TMPDIR/c1-check/development.json" && cmp role_c/test.json "$TMPDIR/c1-check/test.json"
uv run pytest -q tests/test_phase2_c_split.py tests/test_tasks.py
```

## 批准和交给 D

2026-12-06 组里确认后已运行下面的命令并提交了 `role_c/audit.json`。它按当时所有分支重新扫描了一遍，结果和草稿相同：清单不变，测试集 0 题被观察过。

```bash
uv run python -m scripts.phase2_c_split --approve "Hanxiang (team confirmed)"
```

**不要再对 `role_c/` 运行这个脚本。** 重新扫描的分支 commit 会变，所以 `audit.json` 的哈希也会变，D 的 spec 就对不上；不带 `--approve` 还会把批准改回 false。要复查，用上面的 `--out "$TMPDIR/..."`。

D 的 spec（放在 `experiments/` 下的 TOML，路径相对 TOML 所在目录）引用方式：

```toml
[split]
development = { path = "../role_c/development.json", sha256 = "e77e5d7c9b97f99fc4e6278d4b45d4dc1aa53d899ec8d334bfe4d9d8486ee0f6" }
test = { path = "../role_c/test.json", sha256 = "1a469fea67b0ee94aa4aa20583418edd14fe56b435d83c18aa60a0408982583d" }
audit = { path = "../role_c/audit.json", sha256 = "67eacf73746025b3fb027ed57c30e6fbef122c8222a5f7545d7d509ffa5c4b1a" }
```

这些是批准后的值，可以用 `shasum -a 256 role_c/*.json` 核对。D 的 `phase2_aws_prepare prepare` 会自己读文件算哈希。

**注意：** 数据文件变了（GSM8K/HotpotQA 各 70 行，语料 695 段）。之后所有 Phase 2 运行都要用这个分支的 `data/`；之前的试点结果（D 的 3 题、B 的 14 题）是在旧数据哈希下跑的，只作工程验证。

# Phase 2 C-2：调参准备

团队计划 §6、§8 成员 C 第 2 项：6 组参数、记录表、用模拟结果检查选择规则。真实调参的前置条件和命令见下文 C-3 一节。

## 负载规模（`experiments/phase2_c_workload.toml`）

按计划的规模冻结：短任务 10+10、长任务 10、混合 5+5+10（每轮 20 题）。D 的固定 K 基线和 C 的调参必须重放同一条混合轨迹（`phase2_selection` 会比对），所以两者共用这个文件：

- 开发阶段：这个文件加上批准后的 `[split]`，共 6 个场景 × 9 个配置 × 3 轮 = 162 轮，其中混合 54 轮。
- 调参阶段：不手写，用 `scripts/phase2_c_tuning_spec.py` 从 D 跑基线用的 spec 派生（见 C-3）。它只删掉 4 个短/长场景，`seed`、`order_seed`、`repeats`、KV 网格、`[split]` 和 pins 原样保留：轨迹由 seed 决定，D 选出的 KV 设置也要在同一个网格里，否则 D 的工具会拒绝。测试确认派生出的调参矩阵轨迹和开发阶段逐个相同。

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
- 从带 pins 的开发 spec 派生调参 spec 后，D 的工具生成 36 轮，正好是计划里的 6 组，轨迹和开发阶段逐个相同（C-3 的测试）。
- §6.3 规则的边界：多 1 道长任务超时通过、多 2 道不通过；p95 正好 ×1.10 通过；少答对 1 题即使更快也不通过；某轮短任务全部失败时判为缺失、不通过；必须两档到达率都通过；并列按顺序取；两档等权平均。
- 记录表和 D 的判定一致：选中标记只在选中的那一行，每个 ✓/✗ 都对应 D 的检查结果，每张表都有基线对照行。

模拟数据只用来检查流程，不能用来确定参数。

# Phase 2 C-3：调参 runbook

团队计划 §6、§8 成员 C 第 3 项：在开发集上跑 6 组，按 §6.3 选出一组，或者报告没有合格组。**还没跑。** B 已合进 main（b541c5d），A 的任务闸门 `agent.working_set_gate:WorkingSetGate` 也已在 main（629843d）。还缺：

1. D 的开发集基线；
2. 按开发集重新拟合的增长表；
3. 组里批准 GPU 预算（C-2 估约 7–12 h、$7–12）。

数据划分已在 2026-12-06 批准。

## 顺序

| 步 | 谁 | 产出 | 依赖 |
|---|---|---|---|
| 1 | 组里 | `role_c/audit.json` 里 `approved=true`（已完成，2026-12-06） | — |
| 2 | D | 开发集 spec、结果目录、`baseline.json` | 1 |
| 3 | B 或任何人 | 按开发集重新拟合的增长表 | 2 的事件日志 |
| 4 | A | `agent.working_set_gate:WorkingSetGate`（已完成，见 [A 的交接说明](../role_d/role_a_handoff.md)） | — |
| 5 | C | 调参 36 轮、选择证据、记录表 | 2、3、4 |

`phase2_selection tuning` 会逐对比较调参和 D 的开发集运行，所以第 2 步到第 5 步之间以下几样都不能变：

- **实例和构建：** 同一台实例、同一个 llama.cpp 构建、同一个模型文件路径（`$MODEL`）。服务端 props 里记录了 `model_path`。
- **系统：** 不要更新系统包，不要重启进新内核。Python 版本和 `platform.platform()`（含内核版本）都会被比较。
- **配置文件：** 不要改 `config.toml` 和 `agent/config.py`。

这些变化里，pins 不一致会在 `plan` 时被拒绝，本机和 pins 不一致会在 `run` 时被拒绝。agent 配置、Python、OS 不一致，生成器会在申请授权前拒绝。服务端 props 不一致只有 `phase2_selection` 能发现，那时 36 轮已经跑完了。

## 命令（实例上，仓库根目录）

变量沿用 D 的 [aws.md](../role_d/aws.md)：`SERVER`、`MODEL`、`AMI_ID`、`APPROVED_BY`、`MINUTES_LEFT`（这次会话批准的分钟数）、`INSTANCE_RATE`。另外三个目录：

```bash
D_DIR=<D 放 development.toml 和 baseline.json 的目录>
DEVELOPMENT_OUT=<D 的开发集结果目录，含 plan.json、matrix-state.json、runs/>
C_DIR="$PWD/work/p2-c" && mkdir -p "$C_DIR"
```

**第 2 步（D）。** 照 aws.md §3 做，只有一处不同：`--base` 要换成 C 冻结的负载文件，不能用 8 题的 pilot 文件，否则调参轨迹和基线对不上。

```bash
uv run python -m scripts.phase2_aws_prepare prepare --model-file "$MODEL" --image-id "$AMI_ID" \
  --base experiments/phase2_c_workload.toml --development role_c/development.json \
  --split-audit role_c/audit.json --spec "$D_DIR/development.toml"
```

之后 `plan` / `record-approval` / `run` / `phase2_selection baselines` 照 aws.md 执行，`--output` 写到 `"$D_DIR/baseline.json"`。

**第 3 步（增长表）。** 用 D 开发矩阵里每个作业最新一次已完成的运行重新拟合，只用开发集题目。B 的脚本会拒绝清单以外的题：

```bash
events=()
while read -r f; do events+=(--events "$f"); done < <(uv run python -c '
import json, sys; from pathlib import Path
out = Path(sys.argv[1]); jobs = json.loads((out / "matrix-state.json").read_text())["jobs"]
print("\n".join(str(out / j["attempt"] / "events.jsonl") for j in jobs.values() if j.get("state") == "completed"))' "$DEVELOPMENT_OUT")
uv run python -m scripts.phase2_growth --development-manifest role_c/development.json "${events[@]}" \
  --output "$C_DIR/growth-development.json"
```

然后看输出的 `coverage`：`eligible_unique_tasks_by_type` 是每类有完整轨迹的题数。样本不够的类型或步数，会退回 B 设定的 32,768 tokens 保守值。

**第 5 步（C）。** 生成调参 spec 和计划（各只做一次）：

```bash
uv run python -m scripts.phase2_c_tuning_spec --development-spec "$D_DIR/development.toml" \
  --development-out "$DEVELOPMENT_OUT" --baseline "$D_DIR/baseline.json" \
  --task-gate agent.working_set_gate:WorkingSetGate \
  --task-gate-input "growth_table_path=$C_DIR/growth-development.json" --out "$D_DIR/tuning.toml"
uv run python -m scripts.phase2_experiment plan --stage tuning --spec "$D_DIR/tuning.toml" \
  --plan "$C_DIR/tuning-plan.json"
```

A 的闸门构造时读第 3 步的增长表（参数名 `growth_table_path`），spec 用 sha256 锁定这份文件。闸门的预算不写进组件：每组的 `working_set_budget`（32768 / 49152 / 65536）由 D 的工具在运行时传给它。

每次会话（第 N 次）记录授权并运行。`--resume` 会跳过已完成的轮，也可以加 `--arrival-rate light` 只跑一档：

```bash
N=1
TOTAL_MINUTES=$(uv run python -c '
import json, sys, time; from pathlib import Path
rows = [json.loads(p.read_text()) for p in Path(sys.argv[1]).glob("runs/*/attempt-*/status.json")]
used = sum(r.get("duration_s", max(0, (r.get("ended_at") or time.time()) - r["started_at"])) for r in rows if r.get("started_at") is not None)
print(used / 60 + float(sys.argv[2]))' "$C_DIR/tuning-results" "$MINUTES_LEFT")
APPROVAL="$C_DIR/tuning-approval-$N.json"
uv run python -m scripts.phase2_aws_prepare record-approval --plan "$C_DIR/tuning-plan.json" \
  --out "$C_DIR/tuning-results" --file "$APPROVAL" --approved-by "$APPROVED_BY" \
  --minutes "$TOTAL_MINUTES" --hourly-usd "$INSTANCE_RATE"
uv run python -m scripts.phase2_experiment run --stage tuning --spec "$D_DIR/tuning.toml" \
  --plan "$C_DIR/tuning-plan.json" --out "$C_DIR/tuning-results" --approval "$APPROVAL" \
  --llama-server "$SERVER" --model-file "$MODEL" --resume
```

36 轮都完成后，生成选择证据和记录表：

```bash
uv run python -m scripts.phase2_selection tuning --development "$DEVELOPMENT_OUT" \
  --tuning "$C_DIR/tuning-results" --output "$C_DIR/tuning-evidence.json"
uv run python -m scripts.phase2_c_table --baseline "$D_DIR/baseline.json" \
  --tuning "$C_DIR/tuning-evidence.json" --out "$C_DIR/table"
```

## 调参 spec 生成器做了什么

`phase2_c_tuning_spec` 复制 D 的开发 spec，只改四处：

1. 只保留混合 light/queued 两个场景；
2. `pins.project_commit` 换成当前 HEAD，因为加入 A/B 后代码 commit 变了，其余 pins 必须和基线一样；
3. 加上 `[selections].baseline`；
4. 加上 `[components]`。

组件的 path 和 sha256 从 factory 的源文件计算。B 的另外三个参数按 B 的代码默认值写进 spec 冻结：`long_context_tokens=8192`、`min_long_samples=5`、`consecutive_windows=2`。

写出文件前，它会先挡住 D 的工具要到后面才会拒绝的情况：

- **spec 和基线不是一套：** 开发 spec 必须能逐字节重现 `--development-out` 里的 `plan.json`，`baseline.json` 也必须是从这份 plan 的运行选出来的。否则，比如拿错了间隔重新校准前的旧 spec，轨迹会对不上，要跑完 36 轮才被 `phase2_selection` 发现。
- **环境和 D 的运行不同：** 当前 checkout 算出的 agent 配置、Python 版本、`platform.platform()`，必须等于 D 开发集混合运行里记录的值。
- **工作区不干净：** 有 tracked 修改时拒绝，因为 D 的 `run` 要到授权之后才检查这一点。
- **组件不合格：** 跑 D 在运行时才做的组件检查（生产代码、git 跟踪、哈希一致）。
- **其他：** 组件 import 不到；`--out` 不在开发 spec 同一目录（复制过来的 `[split]` 和 pins 路径保持原样）；`--out` 已经存在；写出的 TOML 读回来和原值不一致。

接下来的 `plan` 会检查四样东西和基线完全相同：pins（除 commit）、资源、agent 设置、数据哈希。

## 注意

- **commit：** 开跑前把 A 的代码定下来。拉了新 commit，spec 里的 `project_commit` 就对不上，D 的 `run` 会拒绝。这时要全部重来：新的 spec 文件名、新的 plan 路径、新的结果目录、新的授权。已经跑完的轮不能带过去，因为 `phase2_selection tuning` 要求 36 轮都在同一个结果目录。
- **授权时长：** D 的 `run` 会把结果目录里所有已有尝试的时长都算进授权，所以上面的 `TOTAL_MINUTES` = 已用分钟数 + 这次批准的分钟数。授权到期时间是"记录时刻 + 这个数"，从第二次会话起会晚于会话实际结束，所以真正限制会话时长的是 aws.md §1 的关机定时器。每轮开跑前，剩余授权至少要够预留时间：light 约 37 分钟（最后一题在 855 s 到达，加上 600 s 任务截止和排空等上界），queued 约 23 分钟。
- **结果：** `phase2_selection tuning` 会输出 `eligible` 或 `no-eligible-candidate`，两种都是 C-3 的有效结果。没有合格组时，用记录表里的 ✗ 列说明是哪条约束不满足。有合格组时，下一步是写 `selections.agentgate` 冻结记录（还没做）。
- **记录表报 rows differ：** `phase2_selection tuning` 会用当前代码从 `$DEVELOPMENT_OUT` 重新算基线。如果 A 的提交改了 `phase2_metrics`，记录表会报 rows differ。这时在调参 commit 上重跑 `phase2_selection baselines` 生成一份新的基线证据，只给 `--baseline` 用；spec 里仍然引用原来的 `baseline.json`。
- **下载和提交：** 下载按 aws.md §4。提交时像 D、B 那样整理成 `results/<名字>/`，包含：选择证据、记录表、`tuning.toml`、`tuning-plan.json`、`baseline.json`、`growth-development.json`、授权记录、`raw-logs.tar.gz` 及其 sha256。增长表是调参 spec 用 sha256 锁定的输入，正式阶段还要再用。

## 验证（不需要 GPU）

```bash
uv run pytest -q tests/test_phase2_c_tuning.py
uv run pytest -q tests/test_phase2_c_tuning.py -k changes_four --basetemp "$TMPDIR/c3-demo" \
  && cat "$TMPDIR"/c3-demo/test_builder*0/tuning.toml
```

第二条命令用假 pins、假基线证据和一个假的开发集结果目录生成一份调参 spec。可以对照同目录下的 `development.toml` 看，它和 D 的 `prepare` 输出同样格式。组件用的是 A、B 真实的生产代码；增长表用 B 的历史试点表（`role_b/growth-historical.json`）代替第 3 步的开发集重新拟合结果。

其他由测试确认的事：
- A 的闸门按 D 的 runner 的方式（`agent.open_loop.load_task_gate`）用每一轮的实际参数构造，能成功构造，每组的 `working_set_budget` 都传到了闸门里。参数名写错（比如 `growth_table`）测试会失败。
- B 的组件用的是真的 `AdaptiveKController`，6 组里每一轮传给它的配置它都接受。冻结的三个值就是 B 代码里的默认值，也是 B 在 6 组网格之外的全部参数。
- 生成器重算 agent 配置的方式，和 D 的 `run` 在 B 的 AWS 试点里实际记录的一致（用 `results/part-b-aws-20261201` 的原始日志比对）。
- 每种拒绝情况都有一个测试，并确认被拒绝时不会写出文件。
