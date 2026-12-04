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
