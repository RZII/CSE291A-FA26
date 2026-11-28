# 可发到团队群的交接说明

D 的开放环运行器、FIFO 和请求级 KV 基线入口、配对轨迹、恢复、结果审计与报告草稿已过本地验收。分支是 `phase2-role-d`，本轮运行代码提交 `e3e1c49`。111 项测试通过，2 项需要真实 llama.cpp 服务而跳过。八轮本地 HTTP 夹具日志复审通过。三题真实 GPU 配对与两项原先跳过的真实客户端测试均已验收。该小试只验证部署和采样链路。正式对照待冻结开发集后推进。 [D V1 英文综述](v1_team_review.md)完整命令在仓库的 `role_d/integration.md` 和 `role_d/aws.md`。

- **A** 提供生产 `module:factory`、源码路径和 SHA256、工厂参数和估算所用文件（含哈希）。`try_admit(offer, now_s)` 返回 `AdmissionDecision`，准入时保留估算；`observe(event)` 接收请求及工具事件，`release(offer, now_s)` 在终态释放。写明工作集预算和增长余量的来源。
- **B** 提供生产 Adaptive K 的 `module:factory`、源码路径和 SHA256、控制参数、窗口说明。同步 `on_request_end(feedback)` 返回 `k_current`、`reason`、`feedback_window_valid`。反馈包含请求身份、终态、`cache_n/prompt_n/predicted_n`、`context_overflow`、当前 K、排队和预算信息。未知值保留 null，K 改变写明原因。
- **C** 先给 D 冻结的开发清单及来源审计。清单提供 `partition`、`frozen`、每题 `task_id/task_type/source_id`。审计提供 `approved/method/known_observed_task_ids` 并记录近似重复与共享语料。另行保管冻结的测试清单，待最终冻结校验。
- **D/C 顺序**：D 用开发清单在同一 GPU 配置、两档相同混合轨迹上执行 FIFO K=1/2/4 和 KV 候选，交付 `phase2_selection baselines` 生成的基线与原始目录。A/B 接入后，C 在相同开发轨迹运行 `phase2_experiment plan/run --stage tuning`，再执行 `phase2_selection tuning`。C 交付选中配置、理由、合格证据及引用的路径和 SHA256，由团队冻结最终矩阵。测试集只进入 `--stage final`。
- **当前等待**：历史开发三题 FIFO/KV 小试已结束，账户持有人确认实例已停。正式开发基线要 C 清单，C 调参要 A/B 生产实现及 D 基线，最终四组和报告结果要 C 的完整冻结记录。模型、量化、GPU KV 和缓存保持原候选规模。
