# Phase 2 AWS 真实试点

账户持有人在开机前确认获准实例、Oregon region、AMI、个人剩余额度、已核实单价、本次时长或费用上限，以及实例发起关机时的 **Stop** 行为。沿用 [既有 AWS 手册](../docs/aws_runbook.md) 的实例和登录方式。以下命令部署代码、在已有实例上运行实验和收集结果。

## 1. 部署与检查

本地从仓库根目录运行。变量 `EC2_HOST` 和 `SSH_KEY` 分别指向获准实例的当前地址和有权使用的密钥。

```bash
mkdir -p work/phase2-deploy
git bundle create work/phase2-deploy/role-d.bundle phase2-role-d
(cd work/phase2-deploy && sha256sum role-d.bundle > role-d.bundle.sha256)
scp -i "$SSH_KEY" work/phase2-deploy/role-d.bundle{,.sha256} "ubuntu@$EC2_HOST:"
ssh -i "$SSH_KEY" "ubuntu@$EC2_HOST"
```

远程运行以下命令。每次部署新提交用新 checkout；恢复时在原 checkout 和原输出路径运行。Git bundle 保留 Phase 2 的 clean Git HEAD 校验所需的元数据。

```bash
sha256sum -c role-d.bundle.sha256
git clone --branch phase2-role-d role-d.bundle phase2-role-d
cd phase2-role-d
git rev-parse HEAD
git status --short
export PATH="$HOME/.local/bin:/usr/local/cuda/bin:$PATH"
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv
cat /sys/class/dmi/id/product_name
"$HOME/llama.cpp/build/bin/llama-server" --version
ss -ltn '( sport = :8000 or sport = :8080 )'
uv sync --locked --group analysis
```

首次部署且 CUDA 构建或缓存模型缺失时执行 `bash scripts/aws_setup.sh`，再核验。已备好的实例跳过安装。只在控制台确认关机行为为 Stop 后，账户持有人按批准时长设置 `sudo shutdown -h +"$APPROVED_SESSION_MINUTES"`，并核对 `sudo shutdown --show`。开始实验前从已批会话时长扣除已用准备时间和下载/停机余量。长批次可在 tmux 执行。

## 2. 三题真实 smoke 与配对试点

远程变量 `AMI_ID` 取自控制台，`APPROVED_BY`、`MINUTES_LEFT`、`INSTANCE_RATE` 取自真实授权和当前报价。命令只记录已有授权。真实三题试点用 `pilot` 阶段，现有 `smoke` 阶段使用本地测试后端。默认模型路径来自历史成功部署，缓存根变化时，将 `MODEL` 设为同 SHA 的本地实际文件。

```bash
SERVER="$HOME/llama.cpp/build/bin/llama-server"
MODEL="$HOME/.cache/huggingface/hub/models--bartowski--Qwen_Qwen3-4B-Instruct-2507-GGUF/snapshots/ae44f08e1392f39c0e474af10c3ff8355c8b6688/Qwen_Qwen3-4B-Instruct-2507-Q8_0.gguf"
mkdir -p work/p2-aws
P="$PWD/work/p2-aws"
uv run python -m scripts.phase2_aws_prepare prepare --model-file "$MODEL" \
  --image-id "$AMI_ID" --spec "$P/pilot.toml"
uv run python -m scripts.phase2_experiment plan --stage pilot --spec "$P/pilot.toml" --plan "$P/pilot-plan.json"
uv run python -m scripts.phase2_aws_prepare record-approval --plan "$P/pilot-plan.json" \
  --out "$P/pilot-results" --file "$P/pilot-approval.json" --approved-by "$APPROVED_BY" \
  --minutes "$MINUTES_LEFT" --hourly-usd "$INSTANCE_RATE"
phase2_pilot() {
  uv run python -m scripts.phase2_experiment run --stage pilot --spec "$P/pilot.toml" \
    --plan "$P/pilot-plan.json" --out "$P/pilot-results" --approval "$P/pilot-approval.json" \
    --llama-server "$SERVER" --model-file "$MODEL" --job "$1" --resume
}
phase2_pilot mixed-queued-r0--fifo-k2
```

首轮通过后执行 `phase2_pilot mixed-queued-r0--kv-k2-b65536-m256-h900`。两轮固定 65,536 GPU KV tokens、8 slots、8 GiB host cache、Q8_0、3 秒额外工具延迟，重放三个已观察过的开发任务。校验器检查 build 11669 / 620d2225c、GGUF SHA256、CUDA、L4、二进制和动态库、仓库提交、AMI 记录。每轮开始前约需预留 23 分钟的启动、任务截止与排空上界。预计实际用时较短。

在 `matrix-state.json` 核对目标两个作业为 completed，再以索引中的相对 `attempt` 路径设置下列变量。校验 `audit`、唯一终态和评分、模型身份、`memory.jsonl` 与 `gpu.jsonl` 覆盖、`drain.json` 的 verified_idle。首次 smoke 核对运行链路，八题混合代表轮另用于校准批次耗时。

```bash
uv run python -m scripts.phase2_metrics compare --output-dir "$P/pilot-audit" \
  "$P/pilot-results/$FIFO_ATTEMPT" "$P/pilot-results/$KV_ATTEMPT"
```

发生中断时重新执行原命令。保留原 spec、plan、输出路径、已批准截止时间和正式运行的原 freeze。使用 `--resume` 复算完成轮次并保留之前各次尝试。授权不足时由账户持有人重新决定是否批准新的会话。

## 3. 正式开发与后续阶段

C 提供开发清单及来源审计后，用实际路径设置 `DEV_MANIFEST` 和 `SPLIT_AUDIT`。可把 `--base` 换成试点后已确认的无引用工作负载模板。以新计划独立记录授权，采用上节 `record-approval` 调用，参数绑定对应计划和输出。

```bash
uv run python -m scripts.phase2_aws_prepare prepare --model-file "$MODEL" --image-id "$AMI_ID" \
  --base experiments/phase2_role_d_pilot.toml --development "$DEV_MANIFEST" --split-audit "$SPLIT_AUDIT" \
  --spec "$P/development.toml"
uv run python -m scripts.phase2_experiment plan --stage development --spec "$P/development.toml" \
  --plan "$P/development-plan.json" --mix mixed --arrival-rate light --arrival-rate queued
uv run python -m scripts.phase2_experiment run --stage development --spec "$P/development.toml" \
  --plan "$P/development-plan.json" --out "$DEVELOPMENT_OUT" --approval "$DEVELOPMENT_APPROVAL" \
  --llama-server "$SERVER" --model-file "$MODEL" --mix mixed --arrival-rate light --arrival-rate queued --resume
uv run python -m scripts.phase2_selection baselines --development "$DEVELOPMENT_OUT" --output "$P/baseline.json"
```

先完成 54 轮混合选点，其中 FIFO 18 轮、KV 36 轮。覆盖其余短/长条件的 108 轮时，按获批范围移除 `--mix mixed`，保留两档过滤和 `--resume`。A/B 到齐及 D 交出基线后，C 用同一 `plan` / `record-approval` / `run` 模式执行 `--stage tuning`。正式四组需要 `--stage final`、冻结文件及自己的授权。 [团队输入与命令](integration.md) [完整冻结协议](experiment_protocol.md)

## 4. 下载、校验、停止

远程从仓库根目录打包工作目录。正式批次以同一方法打包相应的实际结果目录。

```bash
tar -czf "$HOME/phase2-pilot-results.tgz" -C work p2-aws
(cd "$HOME" && sha256sum phase2-pilot-results.tgz > phase2-pilot-results.tgz.sha256)
```

在本地执行。核对下载的校验和及目标作业状态后，由账户持有人在控制台执行 **Stop** 并确认 **stopped**。若临近授权截止，优先停机，EBS 中保留的日志可在获批的新窗口取回。保留的磁盘和公网地址需要单独核对费用。 [EC2 生命周期](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-instance-lifecycle.html)

```bash
mkdir -p work/phase2-download
scp -i "$SSH_KEY" "ubuntu@$EC2_HOST:phase2-pilot-results.tgz" \
  "ubuntu@$EC2_HOST:phase2-pilot-results.tgz.sha256" work/phase2-download/
(cd work/phase2-download && sha256sum -c phase2-pilot-results.tgz.sha256)
```

## 5. 时间与费用情景

按历史 Oregon 实例费 **$0.9776/h**，加单个公网 IPv4 **$0.005/h** 和 100 GiB gp3 **$0.08/GiB·月**。旧 20 题短任务约 33 秒/轮，65,536-token 闭环 LongQA 约 604 秒/轮，旧留出约 370–562 秒/轮。小试按 3–10 分钟/轮，批次按 5–10 分钟/轮，另计轮间 10 秒与每会话 15–25 分钟准备和收集。当前实际单价、账户额度和开放环耗时待确认。 [历史成本](../results/aws-validation-20261030/provenance/cost-estimate.json) [AWS EC2](https://aws.amazon.com/ec2/pricing/on-demand/) [AWS EBS](https://aws.amazon.com/ebs/pricing/) [AWS VPC](https://aws.amazon.com/vpc/pricing/)

| 阶段 | 轮数 | 预计实例时间 | 运行期间估算 |
|---|---:|---:|---:|
| 最小真实 GPU smoke，仅 FIFO | 1 | 18–35 分钟 | $0.30–0.58 |
| 配对试点，含当次 smoke | 2 | 21–45 分钟 | $0.35–0.75 |
| D 混合两档正式基线 | 54 | 4.98–9.48 h | $4.95–9.42 |
| D 扩至短、长、混合两档，含上一行 | 162 | 14.28–27.78 h | $14.19–27.61 |
| C 候选调参 | 36 | 3.43–6.43 h | $3.41–6.39 |
| 最终四组，7 场景各 3 轮 | 84 | 7.56–14.56 h | $7.52–14.47 |

以 162 轮开发矩阵计算，配对试点、开发、C 调参与最终累计约 **25.62–49.53 h、$25.47–49.22**。100 GiB gp3 停机后每保留 24 小时估算另加 **$0.27**。首次编译/下载、重跑、额外存储性能、快照和税未计。按最新课程团队预算与日限额核对实际余额。在开大批次前用真实小试替换估计，按本人剩余额度分批批准。


## 6. D 专用 Amazon Linux 实跑与 54 轮预算更新

[真实三题试点记录](validation/aws-pilot-20261127.md)记录了运行环境、校验结果和公开汇总。该实例使用 `ec2-user`，根盘为 50 GiB gp3。Ubuntu 手册的 apt 安装步骤不适用。DLAMI 已提供 Git、CMake 3.22.2、GCC 11.5.0 及 CUDA 13.2.51。模型按已有 Hugging Face 固定版本下载并校验。该系统在 build 11669 构建中将 `native` 错展开为 `compute_`，经 `nvidia-smi` 实测 L4 计算能力为 8.9 后，用以下 CUDA arch 重配。保留相同 llama.cpp 源码、模型与实验参数。

```bash
export PATH="$HOME/.local/bin:/usr/local/cuda-13.2/bin:$PATH"
cmake -S "$HOME/llama.cpp" -B "$HOME/llama.cpp/build" \
  -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=89 -DCMAKE_BUILD_TYPE=Release
cmake --build "$HOME/llama.cpp/build" -j 6 --target llama-server
```

配对三题的整轮实测为 81.32 秒和 67.27 秒，任务 makespan 约 62 秒/轮。实例自启动到资源清理观测为 29 分钟，含 SSH 准备、第一次编译配置失败、成功构建、两次小试、真实客户端检查和打包。按授权的 $0.98/h 和存储配置，到资源清理的估算约 $0.48。账户持有人已确认手动停止实例。实际余额、准确 Stop 时刻和最终账单未提供。

**正式开发优先 54 轮。** 两种到达率各 27 轮，合计 18 FIFO（3 个 K × 2 速率 × 3 重复）和 36 KV（3 个 K × 2 请求预算 × 2 速率 × 3 重复）。正式候选一次 8 题、含 4 道 LongQA，轻载末次预定到达为 315 秒。考虑三题真实排队轨迹约 1 分钟运行时及先前 LongQA 历史，暂给 27 轮排队各 3–7 分钟、27 轮轻载各 6–11 分钟；计入 53 次 10 秒冷却和每会话 20 分钟核验/导出，合计 **4.53–8.58 小时**。按现有实例 50 GiB gp3、公网 IPv4 与 $0.98/h 估算 **$4.49–8.50**。已有可复用构建时适用，磁盘留存、重跑及首次构建另计。用 C 的冻结清单和真实八题代表轮更新估计后再批准批次。

54 轮给出两档混合负载的固定控制与请求级预算选点。它不覆盖独立纯短、纯长或高到达率；后续按团队冻结场景补覆盖，报告长短分层的正确率、等待和超时。
