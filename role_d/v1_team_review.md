# AgentGate · D Version 1 team review

**December 2, 2026 checkpoint.** D owns the baseline policies, the open-loop experiment harness, and the evaluation evidence. The real GPU pilot exercised FIFO and request-level KV admission. The A and B integration hooks are ready for their production components, and the formal sweep needs C's frozen development split.

## Delivered

- **FIFO** pulls from the request queue in arrival order and uses a fixed number of scheduler workers, K. Requests can finish in a different order.
- **Request-level KV admission** keeps FIFO tickets and fixed K. It estimates a reservation from the rendered input, the output cap, and a margin. It admits the head request when the active reservations fit the soft budget, with a logged solo fallback for unknown or oversized reservations. It releases reservations when requests exit. llama.cpp manages its own cache.
- **Experiment harness** replays a hashed arrival trace independent of service completions, applies an arrival-based task deadline, and separates task admission, model requests, and backend drain. It records task and request IDs, resource samples, and terminal outcomes. The audit joins logs, checks trace and runtime parity, and recomputes grades and metrics. Resume preserves old attempts and revalidates completed runs. [Scheduler](../scheduler.py) · [Task replay](../agent/open_loop.py) · [AWS orchestration](../scripts/phase2_experiment.py) · [Audit](../scripts/phase2_metrics.py)

## Real GPU pilot · engineering acceptance

One AWS NVIDIA L4 run per policy, same three known development tasks, same fixed K=2. llama.cpp build 11669 used Qwen3-4B-Instruct-2507 Q8_0, a 65,536-token shared GPU KV pool, eight slots, and an 8 GiB host prompt cache.

| Measured | FIFO | Request KV admission |
|---|---:|---:|
| Offered / terminal / answered / correct | 3 / 3 / 3 / 1 | 3 / 3 / 3 / 1 |
| Timeouts / request records | 0 / 20 | 0 / 20 |
| Task makespan (s) | 62.34 | 62.19 |
| Full run wall time (s) | 81.32 | 67.27 |
| Goodput (correct tasks/s) | 0.01604 | 0.01608 |
| Sampled GPU peak (MiB) | 13,668 | 13,668 |

The paired audit passed with zero residual requests. All 20 KV-policy records were `within_budget`, so this replay verified the real admission path with reservations that fit. It did not exercise budget-induced blocking under pressure. Both live client tests passed. These single-run observations do not establish a throughput, latency, memory, or quality advantage. Full wall time includes startup and cleanup. [Pilot acceptance](validation/aws-pilot-20261127.md) · [Aggregate CSV](validation/v1-pilot-summary.csv) · [Figure PDF](validation/v1-pilot-comparison.pdf)

![Observed makespan and full run time for one matched L4 run per policy](validation/v1-pilot-comparison.png)

## Integration decisions for the review

| Owner | Needed before the next dependent stage |
|---|---|
| A | Production task gate factory with code revision and hashed inputs. Confirm `try_admit(offer, now_s)`, `observe(event)`, and `release(offer, now_s)`. Confirm estimation units, reservations while waiting for tools, and release on all terminal paths. |
| B | Production Adaptive K factory with `on_request_end(feedback)`, K bounds, and window rules. Confirm the `k_current`, `reason`, and `feedback_window_valid` return fields. Confirm cache/prompt/predicted counts, active/queued state, and explicit nulls for missing fields. Each K change needs a logged reason. |
| C | First provide a frozen development manifest with task ID, type and source group, plus the provenance and overlap audit. Keep the frozen test manifest separate. Later provide tuning evidence and the selected configuration with file hashes. |
| D | Keep traces, runtime pins, output cap, deadlines and metric definitions matched. Audit one representative eight-task development run, then execute the approved sweep and hand the selected baseline and run records to C. |

Use the common log IDs and time origin. Keep task working-set estimates, active request reservations, and sampled physical memory separate. Report answered throughput and goodput, timeouts, per-type queueing and latency, and sampled resources. Agree on which configurations and metrics will be frozen before held-out testing. [Interface and manifest formats](integration.md)

## Next experiments

Prioritize 54 mixed development runs over the expanded matrix. Two arrival rates and three repeats give 18 FIFO runs (K=1/2/4) and 36 request-KV runs (the same K values and two request budget settings). The current estimate is 4.53–8.58 hours and $4.49–8.50. Recalibrate it on the representative eight-task run once C supplies the development inputs and the next session is approved. Rank valid baseline settings by mean correct-task goodput across both rates, breaking ties by fewer timeouts, then smaller K. C then tunes on the matching development traces. Freeze the four final policies and extend coverage to short-only, long-only, and high-arrival conditions before final evaluation. This checkpoint used no frozen test data. [Budget and execution order](aws.md)
