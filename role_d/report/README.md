# 英文报告整合

## Phase 2 开发集英文材料

最终报告和 PPT 可使用[英文结果总结、核心对比表和图表](../../results/phase2-role-d-restore-credit/report-and-slides.md)。Restore Credit 的主要比较基于最后 18 轮同批开发集配对。正式四组留出评估等待团队批准[协议调整](../heldout-protocol-proposal.md)。下文的正式结果导入器适用于原协议的最终测试矩阵。

[当前 PDF 草稿](draft.pdf) 将正式 Phase 1、此前 AWS 复现和当前开放环评估方法纳入一个版式。本轮已核对团队的 内部正式 Phase 1 Report 正文、图表和附录。草稿为 Letter、四页双栏正文、一页参考文献。报告里的历史数字可追到 [历史复核](../phase1_review.md) 和 [逐轮 CSV](../historical/runs.csv)。新四组结果留待正式 GPU 测量。

## 复现当前 PDF

在仓库根目录运行下列命令。首条命令需要项目的 `analysis` 依赖。第二条命令使用已安装的 Tectonic，也可以在报告目录用 `latexmk -pdf main.tex`。

```bash
uv run --locked --group analysis python -m scripts.phase2_history --plot
cd role_d/report
tectonic main.tex
```

`main.tex` 使用 US Letter、7 × 9 英寸正文区域、双栏、Times Roman 类字体、10 pt 正文与 12 pt 行距，并从第一页开始编号。引用从新页开始，便于单独检查正文是否为 4–6 页。报告中的历史图有 [PDF](../historical/phase1_aws.pdf) 和 [PNG](../historical/phase1_aws.png) 两个版本。

## 汇入正式证据

从完整最终矩阵的原始运行导出 `comparison.json`。下列命令从仓库根目录运行，`FINAL_PLAN` 指向实际执行时保存的 `plan.json`，`FINAL_COMPARISON` 指向重算出的 `comparison.json`。

```bash
uv run --locked python role_d/report/export_results.py "$FINAL_COMPARISON" --plan "$FINAL_PLAN"
```

导出器验证所有运行均为 `final`、`gpu` 且通过审计，核对完整矩阵的 SHA256、job ID、参数、每轮轨迹哈希与四组重复覆盖。它在 `generated/results.tex` 留下两个数据 SHA256，并生成均值、样本标准差和缺失样本覆盖信息。保留 `comparison.json` 和 `plan.json` 可重新生成表。完整汇总仍以 CSV 为准。若矩阵较大，可在正文引用经团队预先指定的主要条件，将剩余条件的完整表和图放到可复现工件中。

在本目录加入以下 LaTeX 片段，与主文档一起编译。已有小节标题由主文档提供。

| 片段 | 内容 |
|---|---|
| `working-set.tex` | A 的估计方式、准入/释放规则和容量情况 |
| `adaptive-k.tex` | B 的反馈、窗口、上下限和调整理由 |
| `parameter-selection.tex` | C 的数据审计、冻结配置、约束和候选选择记录 |
| `findings.tex` | D 汇入真实结果、消融、失败案例、长短公平性、开销和限制 |

完成正式实验后，用实际资源与版本更新 §3。结合输出 cap、评分配置和各组逐轮数据复核性能变化，检查 Group 3 与 Group 4 的固定或初始 K 是否一致，并准确说明可隔离的比较。报告只在四个团队片段及已导出的正式结果表都存在时显示正式日期。最终编译后核对 4–6 页正文、打印图例可见、参考文献完备和 PDF 页码，然后提交 PDF。
