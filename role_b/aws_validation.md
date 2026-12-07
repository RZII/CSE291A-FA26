# Part B implementation and AWS engineering validation

Validation date: **December 1, 2026, America/Los_Angeles**. The production source
was deployed from `3bd7fce5a049b5fe1fedfbefbfcf44d4c20647fe`, on branch
`yijun/phase2-part-b`, based on D's `763fd59`.

## Delivered and tested

- Production adaptive request concurrency with configurable bounds, thresholds,
  windows and long-context qualification. The scheduler records each decision
  and handles parsed streaming overflow before EOF without releasing active
  reservations. Terminal feedback cannot apply the same overflow twice.
- Development-only initial-context and remaining-growth estimates, including
  final generated output. The historical pilot table uses 30 unique tasks,
  150 executions, 142 eligible complete trajectories and eight excluded error
  trajectories. Repeats contribute per-task maxima before the unique-task p90.
  The unfrozen manifest and table remain explicitly marked as pilot inputs.
- Unit, production HTTP integration, planning and evidence-replay tests.
  Local full regression: **231 passed, 2 skipped, 14.89 s**. The two skips
  require a real llama.cpp service. On AWS, **120 Part B tests passed in 3.69 s**;
  both previously skipped live client tests separately passed in **2.42 s**.

Usage and the A/B interface are in [README.md](README.md). The current defaults
are not C's selected final parameters, and A's production task gate is not part
of this request-only engineering pilot.

## Matched real-model pilot

The two policies replayed the same 14 already-observed development tasks:
10 LongQA, two GSM8K and two HotpotQA, all from the first ten records of each
dataset. Arrivals were 0.25 s apart. Both used 600 s arrival-based task deadlines,
16-step maximum, 1,024-token output cap, three seconds of added tool delay,
temperature zero and the same seed/arrival-trace hash. Fourteen unique tasks
were executed twice; the 28 executions are not 28 independent questions.

The existing instance `i-01d734efb54dbd071` in Oregon ran Ubuntu 24.04,
NVIDIA L4 (23,034 MiB), driver 595.91.07, llama.cpp build 11669 / `620d2225c`
and Qwen3-4B-Instruct-2507 Q8_0. The model SHA256 was
`260b5b5b6ad73e44df81a43ea1f5c11c37007b6bac18eb3cd2016e8667c19662`.
Both policies used 65,536 shared GPU KV tokens, eight slots, an 8,192 MiB
automatic host prompt cache and prefix reuse. Startup logs and runtime pins
were checked before execution.

| Observed, one run per policy | Fixed request KV, K=2 | Request KV + adaptive K |
|---|---:|---:|
| Offered / answered / correct | 14 / 14 / 9 | 14 / 14 / 9 |
| Failures / timeouts / rejected | 0 / 0 / 0 | 0 / 0 / 0 |
| Requests | 91 | 89 |
| Task makespan, seconds | 165.104 | 252.069 |
| All-task arrival-to-terminal p95, seconds | 162.280 | 249.266 |
| Correct tasks/second | 0.054511 | 0.035705 |
| Full run, including startup/cleanup, seconds | 170.393 | 257.877 |

**The adaptive policy was slower in this pilot.** Both policies answered the
same number correctly. This validates the implemented control path, not a
performance advantage. One pair is insufficient to establish a stable
performance difference or isolate its cause. No thresholds were changed after
seeing these results. A's task gate and C's controlled development selection
remain necessary before evaluating the full AgentGate strategy.

## What the controller actually did

The initial K was 2, bounds were 1-4, windows contained 20 dispatched terminal
requests, and low/high reuse thresholds were 0.40/0.70. A long continuation
required step > 1 and at least 8,192 input tokens; five valid samples were
required for a reliable window.

| Window ending at request | Valid long samples | Weighted reuse | Decision |
|---|---:|---:|---|
| 20 | 0 | unavailable | Hold K=2; first sparse window |
| 40 | 0 | unavailable | Raise K=2 to 3; second clean sparse window, backlog and budget fit |
| 60 | 5 | 0.868805 | Hold K=3; first high-reuse window |
| 80 | 20 | 0.900746 | Hold K=3; no request backlog |

The last nine requests form an incomplete window. All **89 controller decisions
were replayed exactly**, with two valid closed long-context windows and one K
change. All 89 `request_prepared` events had usable current input counts and
produced growth lookups from the previously fitted table. No pilot outcomes
were used to refit that table.

All 89 adaptive admissions logged `within_budget`. Peak active reservations
were **57,154 tokens <= floor(65,536 x 0.90) = 58,982**; peak active requests
were three. These are software reservations, not exact resident KV measurements.

![Observed adaptive request concurrency](../results/part-b-aws-20261201/adaptive-k.png)

## Isolated live overflow and client checks

After both pilot runs drained and stopped their services, an independent
synthetic probe started the same real model and production scheduler. It sent
an input exceeding the runtime context limit with a one-token output cap.
The runtime returned **HTTP 400 with a parsed context overflow**. The immediate
signal reduced **K=2 to 1**, and the later terminal left K at 1, confirming that
the overflow was applied once. This was a synthetic engineering input, not a
dataset task or performance observation.

The two real client stream/non-stream checks also passed. Probe cleanup left
ports 8000/8080 idle. Before collecting the archive, `nvidia-smi` reported
**0 MiB used and no GPU compute processes**. The full pipeline exited zero.

## Audit limits and resource cleanup

Both D cross-log audits and the paired comparison passed. Each run retains a
sampling warning: the maximum in-run memory-sample gaps were **2.807 s** for
adaptive and **3.253 s** for fixed K, exceeding three configured 0.5 s intervals.
Resource peaks remain sampled peaks; the warnings were not removed or filled
with artificial samples.

An initial setup attempt found no GGUF because the cached filename was a
symlink. The lookup was corrected to follow symlinks, before starting any model
run; its failed exit record is preserved in the archive. Model and runtime
hash verification then passed.

The instance launched at **15:58:14 PST**. An OS shutdown guard was set for
**16:38:47 PST**, and the existing instance shutdown behavior was checked as
**Stop**. After download verification, normal shutdown was requested at
**16:09:51 PST**, earlier than the guard. Final state observations and the
compute estimate are recorded in [provenance.json](../results/part-b-aws-20261201/provenance.json).
The authenticated EC2 console confirmed **stopped at 16:16:51 PST**, without
force stop. This is an observation time, not the exact state-transition time.
Launch-to-shutdown-request compute is approximately **$0.19** at the previously
verified $0.9776/hour rate; this is not a current-price check or final bill and
excludes additional charges. The retained EBS volume remains available for the team.

## Evidence and reproduction

- [Compact run summaries](../results/part-b-aws-20261201/summary.json)
- [Part B decision/growth audit](../results/part-b-aws-20261201/part-b-audit.json)
- [Live overflow and client results](../results/part-b-aws-20261201/live-probe.json)
- [Raw archive](../results/part-b-aws-20261201/raw-logs.tar.gz) and
  [archive SHA256](../results/part-b-aws-20261201/raw-logs.tar.gz.sha256)

The downloaded archive matched the server SHA256 and all **85 internal raw-file
hashes**. The archive contains complete run directories, model/scheduler logs,
arrival trace, runtime pins, decisions, task trajectories, growth lookups,
replay records, comparison tables and the synthetic probe. A local replay and
cross-log audit after download also passed.

```bash
mkdir -p work/part-b-recheck
tar -xzf results/part-b-aws-20261201/raw-logs.tar.gz -C work/part-b-recheck
```

Use `part-b-aws/results/matrix-state.json` to resolve each recorded relative
attempt path. Run the audit command in [README.md](README.md) against the
adaptive attempt, writing into a new output directory. Original paths in
saved provenance identify the actual AWS run and do not require recreating
that absolute directory. Keep the original archive and raw inputs unchanged.
