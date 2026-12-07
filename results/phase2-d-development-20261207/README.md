# Phase 2 D 正式开发集基线 · 2026-12-07

在 AWS g6.2xlarge / NVIDIA L4 上用 `6aa1230` 执行 54 轮开放环开发复放。模型为 Qwen3-4B-Instruct-2507 Q8_0，llama.cpp build 11669 / `620d2225c`。服务实际为 65,536-token GPU KV 池、8 slots 和 8,192 MiB host prompt cache。每轮 20 题，5 GSM8K、5 HotpotQA、10 LongQA。轻载每 45 秒到达一题，有排队负载每 3 秒一题。两条校准轮通过正式逐轮审计，已经算进 54 轮。

18 轮 FIFO、36 轮 request-level KV admission。1,080 次任务执行全部完成，824 次答对，失败、超时、拒绝和取消均为 0。所有轮次排空。25 轮记录了主机内存采样间隔超过配置间隔三倍的警告，保留有采样时刻的峰值，可能漏掉两个采样点之间的峰值。相同开发题重复执行，1,080 是执行次数。结果仅用于开发集选点。

| 开发选点 | 轻载答对题/分钟 | 排队答对题/分钟 | 两档等权 |
| --- | ---: | ---: | ---: |
| FIFO K=1 | 1.109 | 4.393 | 2.751 |
| KV K=1，预算 65,536，margin 256，headroom 0.90 | 1.109 | 4.354 | 2.732 |

按两档平均答对吞吐等权排序，并列时先选平均超时较少、再选 K 较小、最后按 profile ID。详细证据在 [baseline.json](baseline.json)，其 SHA-256 为 `72b3481a1afbc0673668988d06ba9dc1b88fc93b89016a11235ed6600872f884`。参见 [候选条件表](conditions.csv)、[54 轮汇总](runs.csv)、[K sweep](fifo-k-sweep.pdf) 和 [到达率对照](arrival-rate.pdf)。平均吞吐的轮内分母是首次计划到达至最后任务终态的时长。

## 冻结输入与证据

- [正式运行配置](development.toml) 和 [正式计划](development-plan.json) 原样保留。计划设计哈希为 `5c7acc0ffe3ba8ff8f078fe394e2311fe4aab15fa3fab37798cf05bd989d369c`。
- [实际使用的批准审计](effective-audit.json) 由 Jinglei Xu（Role D）独立批准，保留 C 的历史曝光覆盖。使用 SHA-256 `ce211f7ef7839ab295c94c960ff2b062dd98404d2497088446b47b8d9f7cf076`。后合入 main 的团队审计与这次已执行计划的审计是不同文件版本。沿用 [冻结开发清单](../../role_c/development.json)、原数据哈希和共享 HotpotQA 检索语料。
- [开发复算包](replay-evidence.tar.gz) 和 [它的 SHA-256](replay-evidence.sha256) 提供原始 `results/plan.json`、矩阵状态、54 轮计时/反馈/采样、开发集的最终作答及评分字段。完整轨迹、工具内容、stdout、服务器日志正文不在此包内。缓存分析保留原始时戳与解析所需的缓存行。包中的计划字节和运行时证据用于 C 的检查；原始输出与复算包的范围分别记录。
- 完整原始归档 `delivery.tgz` 已验证，包含 54 轮全量日志和原始校验记录。其 [SHA-256](raw-archive.sha256) 可公开核验。原始归档保存在 D 工作区的 `work/phase2-results/2026-12-06-formal-development/` 和 D 专用实例保留 EBS 上的 `~/phase2-development-6aa1230/`。需完整原始日志时向 D 获取。执行至请求 Stop 估计约 8.52 小时、$8.42，按实际账单为准。SSH 在停机请求后离线。

## C 交接

在团队仓库根目录的任意 checkout，可获取开发复算输入并离线重新计算选择。复算输出另存，保留原版 `baseline.json` 供正式计划引用。

```bash
DELIVERY="$PWD/results/phase2-d-development-20261207"
(cd "$DELIVERY" && sha256sum -c replay-evidence.sha256)
OFFLINE_OUT="$(mktemp -d)"
tar -xzf "$DELIVERY/replay-evidence.tar.gz" -C "$OFFLINE_OUT"
uv run python -m scripts.phase2_selection baselines \
  --development "$OFFLINE_OUT/results" --output "$OFFLINE_OUT/baseline-recheck.json"
```

正式调参请使用记录的运行环境。C 的生成器要求原始计划路径、字节和 Python/OS 一致，GPU 预检还要求模型、二进制及运行库哈希，不能把历史路径随意替换了再用原 plan 作为证据。这些路径是 **AWS 留存 EBS 上的路径**，与 D 的个人电脑无关。首选团队获批使用原环境，若要恢复输入，从本目录复制原配置/审计/选点到 `$HOME/phase2-development-6aa1230/`；开发 manifest 原件由团队仓库提供，放在配置所列 `repo/role_c/development.json`。完整 `results/` 已在该 EBS；缺失时可从复算包恢复到原路径。新环境若无法满足原 pins，则先与团队确认可比较的实验处理。

在该环境的当前干净代码 checkout 中，从已审计开发 `events.jsonl` 拟合 B 的正式增长表，核对 frozen manifest SHA 和覆盖，再用 C 工具派生计划：

```bash
D_DIR="$HOME/phase2-development-6aa1230"
DEVELOPMENT_OUT="$D_DIR/results"
C_DIR="$PWD/work/p2-c"
mkdir -p "$C_DIR"
events=()
while IFS= read -r file; do events+=(--events "$file"); done < <(
  python3 - "$DEVELOPMENT_OUT" <<'PY'
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
states = json.loads((root / "matrix-state.json").read_text())["jobs"]
for job, row in states.items():
    if job.startswith("mixed-") and row["state"] == "completed":
        print(root / row["attempt"] / "events.jsonl")
PY
)
test "${#events[@]}" -eq 108
uv run python -m scripts.phase2_growth --development-manifest role_c/development.json \
  "${events[@]}" --output "$C_DIR/growth-development.json"
uv run python -m scripts.phase2_c_tuning_spec --development-spec "$D_DIR/development.toml" \
  --development-out "$DEVELOPMENT_OUT" --baseline "$D_DIR/baseline.json" \
  --task-gate agent.working_set_gate:WorkingSetGate \
  --task-gate-input "growth_table_path=$C_DIR/growth-development.json" --out "$D_DIR/tuning.toml"
uv run python -m scripts.phase2_experiment plan --stage tuning --spec "$D_DIR/tuning.toml" \
  --plan "$C_DIR/tuning-plan.json"
```

确认六组候选 × 两档 × 三次，共 36 轮。两档混合任务轨迹哈希与开发阶段对应位一致。保留原质量门槛：分别比较平均答对数、长题超时率和短题成功者 p95，再在合格配置中比较答对吞吐。GPU 会话单独授权。参见 [C 运行手册](../../role_c/README.md)。

## D 最终留出实验的入场条件

C 提供两档真实 36 轮调参证据、参数冻结记录和哈希、正式增长表及拟合出处。若无合格参数，先由团队在未运行留出数据时确定后续协议。D 核对四组配置、A/B 生产组件源码 pin、冻结留出 manifest 及批准的来源审计、共享语料和运行时一致性。团队确认场景、重复次数、低收益场景、顺序与预算；把计划 SHA 写入团队 `freeze.json`，另存真实 GPU 授权。验收以同轨唯一终态、评分重算、无泄漏、逐轮排空、资源采样及短/长任务分层指标为准。开发选点保持冻结。
