# Role D · Development-set results for the team report

We completed 132 GPU development rounds on NVIDIA L4. The original formal study comprised 54 baseline and 36 tuning rounds. The 42 supplementary rounds covered strict K=1, bounded backfill, Adaptive K backfill, original elastic reservations and the final Restore Credit comparison. Formal tuning produced no eligible AgentGate candidate. The supplementary experiments did not produce one either. [Run index](development-runs.csv) · [Historical development evidence](../phase2-role-d-optimization/)

## Report text

Our primary comparison for Restore Credit used 18 interleaved runs on the original L4 instance. FIFO K1, original elastic reservation and Restore Credit each replayed the same six development traces, with three light-load and three queued replicates and 20 tasks per run. Restore Credit caps outstanding discounts to task working-set estimates during tool waits at 6,554 tokens. Both elastic arms use Adaptive K and the same bounded backfill policy. FIFO uses fixed K=1.

Under queued load, Restore Credit reduced mean long-task model service from 4.633 to 2.858 seconds per request (38.3%) and raised correct-task throughput from 3.401 to 4.062 per minute (19.4%) relative to original elasticity. These changes had the same direction in all three paired queued traces. Short-task p95 increased in all three, from a mean of 27.073 to 89.269 seconds. Same-batch FIFO K1 achieved 4.457 correct tasks per minute and a short-task p95 of 25.877 seconds. Under light load, Restore Credit slightly lowered short-task p95 relative to original elasticity and slightly increased mean long-task request service time. Its correct-task throughput declined. No long task timed out in any arm. Restore Credit missed the light-load correct-count and short-p95 gates and the queued short-p95 gate. [Formal gate evidence](gpu/quality-gate-evidence.json) · [Paired differences](gpu/paired.csv)

Across both loads, restorations above the 65,536-token logical task working-set budget fell from 151 to 20, and the peak at restoration fell from 125,651 to 89,398 tokens. The observed shared discount reached its 6,554-token cap. The trace audit found no new task admission while the logical work set was above its budget and confirmed the observed request-level KV admissions followed their separate budget and concurrency rules. The remaining 20 restorations show the cap did not eliminate logical exceedances. [Independent results](gpu/independent-results.json)

## Core comparison table

Values are means of three runs per policy and load. Short-task p95 is computed per run from successful short-task end-to-end latency, then averaged. Long service time is scheduler-measured model service per long-task request, averaged per run. Correct throughput divides correct tasks by time from first planned arrival to last terminal outcome. All long-timeout rates were 0%.

| Load | Policy | Correct / 20 | Correct / min | Long service (s / request) | Short p95 (s) | Gates missed |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Light | FIFO K1 | 16.000 | 1.109 | 1.122 | 10.258 | Reference |
| Light | Original elasticity | 16.000 | 1.111 | 1.186 | 11.684 | Short p95 |
| Light | Restore Credit | 15.667 | 1.088 | 1.195 | 11.463 | Correct count, short p95 |
| Queued | FIFO K1 | 15.000 | 4.457 | 1.843 | 25.877 | Reference |
| Queued | Original elasticity | 14.333 | 3.401 | 4.633 | 27.073 | Correct count |
| Queued | Restore Credit | 15.000 | 4.062 | 2.858 | 89.269 | Short p95 |

Per load, the unchanged gates require mean correct count at least FIFO's, long-timeout rate at most five percentage points above FIFO's and short p95 at most 110% of FIFO's. The queued short-p95 ceiling was 28.465 seconds. The 18 runs produced 93/120 correct tasks for FIFO, 91/120 for original elasticity and 92/120 for Restore Credit.

## What the study establishes

- **Task admission and model service are distinct bottlenecks.** In the earlier K=1 diagnostic, bounded backfill cut queued short-task entry wait from 28.44 to 18.14 seconds and short p95 from 86.41 to 80.01 seconds. Correct throughput changed from 4.413 to 4.397/min. The earlier Adaptive K diagnostic saw original elasticity cut queued short p95 from 66.26 to 25.64 seconds relative to bounded backfill while correct throughput fell from 4.009 to 3.545/min. Use those comparisons as historical mechanism evidence. In the final same-batch comparison, original elasticity's queued p95 was 27.073 seconds against FIFO's 25.877 seconds.
- **Request concurrency and short-task latency can trade off against throughput.** In the earlier elastic diagnostic, more long requests ran at higher observed K or with more requests in flight, and long model service increased. The final capped-credit comparison shows that reducing logical restoration pressure can coincide with faster long-request service, higher correct throughput and a much worse short-task tail. The task-level estimate and the request-level KV budget constrain different operations.
- **The mechanism behind longer service is unresolved.** Dynamic K follows feedback and co-varies with workload and context. The historical reuse and prompt-token proxies did not show a corresponding increase in long-task prefix work per continuation. The logs cannot identify which prefixes were evicted or recomputed, isolate K's causal effect or attribute every short-task delay to a restoration event. Six final-batch rounds had gaps in device memory sampling. Each load had three matched traces, so the metrics describe this development batch without a claim about a wider workload or the held-out set. [Earlier attribution](attribution-and-migration.md)

## Slide assets

1. **Performance and quality.** Use the [matched development comparison chart](figures/matched-development.png). Point out the queued improvement in long service and correct throughput over original elasticity, then the 89.3-second short p95 and the failure against FIFO's gate.
2. **Logical budget and decision.** Use the [restoration budget chart](figures/restore-budget.png). State that the credit cap reduced overshoots and that the unchanged quality gates left the original final protocol without an eligible AgentGate configuration.

The figures can be regenerated from the published independent results by running `uv run --locked --group analysis python results/phase2-role-d-restore-credit/render_figures.py` at the repository root.
