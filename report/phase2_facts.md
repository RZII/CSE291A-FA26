# Phase 2 report: key facts

Source of truth for the Phase 2 report draft. Every number here was recomputed from raw run logs with
`scripts/phase2_slot_results.py` (which calls D's `analyze_run`) unless marked otherwise.
Section 9 (held-out) was filled in on 2026-12-09 23:35 PST; nothing is pending.

Last updated: 2026-12-10 00:05 PST (development and held-out results final).
Revision 3: held-out equal-work correction and four smaller fixes from the report session's cross-check of section 9, marked [rev3].
Revision 2: corrections found by the report session's cross-check against raw logs are applied and marked [rev2].

---

## 1. One-paragraph summary

On a single 24 GB GPU, the FIFO baseline spends a large share of its time recomputing agent contexts and saving
them to host memory (section 5): the shared KV pool saves an idle context on nearly every request, and contexts
displaced by other tasks are recomputed. We give each of 3 server slots its own KV
region (same total KV budget) and make the scheduler prefer requests whose task context is already resident in a
slot. On 140 development tasks arriving every 3 s, this cuts makespan by 36-43% across three arrival orders
(throughput x1.57-1.78) [rev2], with no measurable loss in correctness, no failures, and shorter latency for both short
and long tasks. The best tuned simple baseline (FIFO with 2 concurrent requests) reaches only -19% there. With light
load or short-context tasks the benefit is about zero, as expected. On the 50 held-out tasks, run once with the arms
fixed beforehand, the direction holds but the gain is smaller: makespan -11% and -12% at matched work (-30% in one
run where the baseline did more work), server time -25%, correctness identical, and tuned FIFO K=2 is comparable on makespan and latency (section 9). The held-out workload
carries about ten times less long-context work, which is our explanation for the smaller gain.

## 2. Setup (fixed in all comparisons)

| Item | Value |
|---|---|
| Machine | AWS g6.2xlarge, NVIDIA L4 (23,034 MiB), us-west-2 |
| Runtime | llama.cpp build 11669, commit `620d2225c` |
| Model | Qwen3-4B-Instruct-2507, GGUF Q8_0, temperature 0, all layers on GPU |
| Agent | max 16 steps per task; task deadline 600 s counted from scheduled arrival; `cache_prompt` on |
| Tool delays | 3 s added to every tool call: `python`, `search`, and `read_page` (which uses the search delay) [rev2]; controlled idle time between steps |
| Arrivals | open loop: one task every fixed interval, regardless of completions |
| Admission at task level | at most 16 tasks active at once; others wait in a queue of 64 |
| Runner | `scripts/phase2_experiment.py` (D's runner): starts server, scheduler, agents; audits each run |

Task types:
- `gsm8k`: arithmetic word problems, uses the `python` tool. Short context.
- `hotpotqa`: multi-hop QA, uses the `search` tool. Short context.
- `longqa`: question about a ~10K-word document read page by page with `read_page` (about 14 pages).
  [rev2] The model decides how far to read: median 5 steps and about 6K tokens of final context; the maximum is
  16 steps and about 18.1K tokens. This is the long-context, multi-step task.
- "short" = gsm8k + hotpotqa; "long" = longqa.

Splits (frozen by role C, `role_c/development.json`, `role_c/test.json`):
- development: 140 tasks (50 gsm8k, 50 hotpotqa, 40 longqa)
- held-out test: 50 tasks (20 gsm8k, 20 hotpotqa, 10 longqa), no overlap in task or source IDs

## 3. Baseline

FIFO request queue, 1 request in flight at a time (K=1), llama-server with one shared KV pool:
`-c 65536 -np 8 -kvu --cache-ram 8192`. KV buffer on GPU: 9216 MiB. Host prompt cache: up to 8192 MiB.
With a shared pool the server moves an idle task's context out to host RAM and back when slots are reused.

K=1 was the team's best fixed concurrency on the 20-task development workload (D's sweep over K = 1, 2, 4,
`results/phase2-d-development-20261207/`). On the 140-task workload K=2 turned out better (section 6.2).

## 4. The method

Two changes, both in how memory for agent contexts is managed. Same model, same total KV budget.

**(a) Server: one KV region per slot.** `-c 65280 -np 3 -no-kvu --no-cache-idle-slots --slot-save-path DIR`
- 3 slots x 21,760 tokens = 65,280 tokens, KV buffer 9180 MiB (baseline: 65,536 tokens, 9216 MiB).
- 3 is the largest slot count that still fits the biggest task: the largest context seen is about 18.1K tokens;
  65,536 / 4 = 16,384 would not fit it.
- A slot keeps its context after a request (`--no-cache-idle-slots`), so the next step of the same task only
  pays for its new tokens.

**(b) Scheduler: slot-aware request order** (`slot_policy.py`, about 150 lines; enabled with
`scheduler.py --policy slot-aware --slots 3 --erase-finished`, K=1). Each time the server is free it picks:
1. a request that has waited more than 30 s (no starvation); otherwise
2. a request whose task is already resident in a slot, oldest first (costs nothing extra); otherwise
3. the request cheapest to bring in: a brand-new task before a previously swapped-out one, smaller context first.
A task without a slot gets a free slot if there is one, else the slot holding the fewest tokens.
A slot is free when empty, when its task gave a final answer, or after 20 s without use. When a task finishes,
the scheduler tells the server to erase that slot.

The policy only uses what a scheduler sees online: task id, arrival order, and the token counts llama.cpp
returns with each response. It does not look at task type or future steps.

Arm names used below: `fifo-k1` = baseline; `fifo-kN` = baseline with N concurrent requests;
`fifo-k1-aN` = baseline with at most N active tasks; `fifo-k1-split3` = change (a) only, FIFO order
(the "simple fixed cache policy"); `slot-aware-k1-split3` = (a) + (b), the method.

## 5. Why: where the baseline's time goes

Development, 140 tasks, 3 s arrivals, seed 291. "Service" = total time the server spent on requests.

| | baseline `fifo-k1` | `fifo-k1-split3` | method `slot-aware-k1-split3` |
|---|---|---|---|
| Makespan | 910.1 s | 752.3 s | 546.9 s |
| Service time | 874.7 s | 714.9 s | 512.6 s |
| - prompt processing (prefill) | 296.6 s | 165.6 s | 129.0 s |
| - token generation | 393.0 s | 369.4 s | 358.3 s |
| - everything else (context moves, slot handling) | 185.0 s | 180.0 s | 25.3 s |
| Prompt tokens computed | 977K | 569K | 450K |
| Prompt tokens reused from cache | 1,106K | 1,491K | 1,498K |
| Context saves to host RAM (`grep -c 'saving prompt with length' llama.log`) [rev2] | 477 | 406 | 134 |

Reading [rev2]: the three arms do the same work (same tasks, about the same number of steps and generated tokens).
The baseline pays two separate costs:
- **Recomputation** (prefill 297 s, 977K prompt tokens computed): contexts displaced by other tasks are recomputed.
  Capping active tasks removes most of it: prefill is 134 s with at most 6 active tasks (`fifo-k1-a6`).
- **Saving contexts to host RAM** (the 185 s of "everything else"): the shared-pool server saves the idle slot's
  context on nearly every request: 477 saves for 512 requests. This does **not** depend on how many tasks are
  active: "everything else" is still 187.5 s with at most 6 active tasks (475 saves) and with at most 3 (469 saves).
  So it is a property of the shared pool's default idle-slot caching, not of displacement.
Per-slot KV with FIFO order removes much of the recomputation but still saves constantly (406 saves, 180 s),
there because FIFO order keeps evicting live tasks. Adding the slot-aware order cuts saves to 134 and
"everything else" to 25 s.
(An earlier version of this file gave 63 saves for the baseline; that came from D's log parser, which misses the
shared pool's idle-slot saves. The grep count above is the correct one.)

In the method, 197 of 500 requests found their task already resident; 163 requests evicted a live task.
(So there is still headroom: the 16 active tasks compete for 3 slots.)

Stage-0 measurement on the L4 (own harness, `explore/pilot/stage0.py`): moving a context out to host RAM costs
about 73 ms per 1,000 tokens and moving it back about 22 ms per 1,000 tokens, so one swap of an 18K-token
context costs about 1.7 s.

Related negative result from teammate Yijun (role B, `results/phase2-profile-optimization/`): keeping idle slots
resident in the *shared* pool made the 20-task queued workload slower, 498 s vs 202 s, because the pool fills
(about 65,486 tokens) and forces purges and uncached long prefills. Retention only pays off once each slot has
its own region. This is the motivation for change (a).

## 6. Development results

All runs: audit valid. One run per cell: at temperature 0, repeated runs of the same trace give identical answers,
correct sets and step counts (checked on the 20-task pilot, 3 repeats per arm); only timing varies, with makespans
within 1.2% (baseline queued 202.3 / 204.4 / 204.6 s; method 130.5 / 130.6 / 131.3 s) [rev2]. So variation is
measured across arrival orders (seeds) instead.

Column meanings: done = tasks that produced an answer / offered; fail = timeouts + failures + rejections;
steps = model requests (equal steps means equal work); tasks/min = completed tasks per minute of makespan;
latency = arrival to finish, p50 / p95 in seconds; lost/won = tasks correct only in the baseline / only in this arm.

### 6.1 Main comparison: three arrival orders (140 tasks, 3 s arrivals)

| Seed | Arm | done | fail | correct | steps | makespan | tasks/min | short p50/p95 | long p50/p95 | lost/won |
|---|---|---|---|---|---|---|---|---|---|---|
| 291 | fifo-k1 | 140/140 | 0 | 98 | 512 | 910.1 s | 9.23 | 56 / 221 | 199 / 488 | - |
| 291 | slot-aware-k1-split3 | 140/140 | 0 | 98 | 500 | 546.9 s (-40%) | 15.36 | 35 / 59 | 54 / 156 | 2 / 2 |
| 292 | fifo-k1 | 138/140 | 2 | 98 | 513 | 967.1 s | 8.56 | 65 / 321 | 256 / 587 | - |
| 292 | slot-aware-k1-split3 | 140/140 | 0 | 100 | 511 | 552.0 s (-43%) | 15.22 | 38 / 72 | 75 / 175 | 1 / 3 |
| 293 | fifo-k1 | 140/140 | 0 | 97 | 489 | 842.5 s | 9.97 | 219 / 368 | 348 / 539 | - |
| 293 | slot-aware-k1-split3 | 140/140 | 0 | 99 | 500 | 535.4 s (-36%) | 15.69 | 78 / 106 | 114 / 203 | 0 / 2 |

- Makespan: -40%, -43%, -36% (mean -40%). Throughput: x1.66, x1.78, x1.57.
- Correct: 98/100/99 vs 98/98/97. Paired over the three seeds: 3 tasks lost, 7 won. No evidence of a quality
  loss; the difference is within the flip noise described in section 8.
- Failures: the baseline timed out on 2 tasks with seed 292; the method had none.
- All-task latency p50 / p95 (s): seed 291 66 / 398 -> 39 / 126; seed 292 118 / 470.5 -> 42 / 140 [rev2];
  seed 293 263 / 465 -> 85 / 185.
- Long tasks are not penalized: long p95 drops from 488-587 s to 156-203 s.

### 6.2 Against tuned simple baselines and method variants (seed 291)

| Arm | what it is | done | correct | steps | makespan | vs baseline | short p50/p95 | long p50/p95 | KV tokens peak |
|---|---|---|---|---|---|---|---|---|---|
| fifo-k1 | baseline | 140/140 | 98 | 512 | 910.1 s | - | 56 / 221 | 199 / 488 | 18,126 |
| fifo-k2 | baseline, 2 concurrent requests | 140/140 | 100 | 499 | 732.7 s | -19% | 26 / 111 | 102 / 313 | 33,123 |
| fifo-k4 | baseline, 4 concurrent requests | 140/140 | 99 | 511 | 1013.6 s | +11% | 26 / 91 | 91 / 595 | 63,297 |
| fifo-k1-a6 | baseline, at most 6 active tasks | 140/140 | 101 | 510 | 763.9 s | -16% | 108 / 176 | 154 / 304 | 18,118 |
| fifo-k1-a3 | baseline, at most 3 active tasks | 140/140 | 99 | 510 | 834.7 s | -8% | 145 / 266 | 182 / 350 | 18,130 |
| fifo-k1-split3 | per-slot KV, FIFO order (fixed cache policy) | 140/140 | 101 | 509 | 752.3 s | -17% | 46 / 148 | 146 / 341 | 51,609 |
| **slot-aware-k1-split3** | **the method** | 140/140 | 98 | 500 | **546.9 s** | **-40%** | 35 / 59 | 54 / 156 | 47,022 |
| slot-aware-k1-split3-a6 | method, at most 6 active tasks | 140/140 | 99 | 512 | 572.4 s | -37% | 42 / 73 | 68 / 151 | 45,025 |
| slot-aware-k1-split3-a3 | method, at most 3 active tasks | 140/140 | 99 | 501 | 679.6 s | -25% | 95 / 161 | 116 / 215 | 34,024 |
| slot-aware-k2-split3 | method, 2 concurrent requests | 140/140 | 99 | 512 | 682.9 s | -25% | 11 / 108 | 99 / 286 | 51,319 |
| slot-aware-k3-split3 | method, 3 concurrent requests | 140/140 | 97 [rev2] | 512 | 645.2 s | -29% | 15 / 34 | 61 / 243 | 54,094 |

- Best simple baseline: FIFO with 2 concurrent requests, -19%. Tuning concurrency or capping active tasks
  does not reach the method's -40%.
- More concurrency is not monotone: K=4 on the shared pool is *slower* than K=1 (pool nearly full at 63K tokens,
  long p95 595 s). This is the "admitting too much" side of the course's core question.
- Capping active tasks at 3 (one per slot, so nothing is ever swapped) is worse than letting 16 run: the GPU
  idles while the 3 admitted tasks wait on their 3 s tool calls. This is the "admitting too little" side.
- For the method, K=1 with 16 active tasks is the best variant; K=2 / K=3 lower short-task latency
  (p50 11-15 s) but lengthen makespan. No variant beat the configuration we had fixed, so nothing was changed.

### 6.3 Workload mixes (seed 291)

| Workload | Arm | done | fail | correct | steps | makespan | vs baseline | latency p50/p95 |
|---|---|---|---|---|---|---|---|---|
| 40 long tasks, 3 s arrivals | fifo-k1 | 34/40 | 6 timeouts | 20 | 281 | 717.0 s | - | 313 / 600 |
| | fifo-k1-split3 | 40/40 | 0 | 21 | 282 | 625.0 s | -13% | 282 / 514 |
| | slot-aware-k1-split3 | 40/40 | 0 | 21 | 296 | 349.5 s | -51% | 95 / 254 |
| 100 short tasks, 1 s arrivals | fifo-k1 | 100/100 | 0 | 75 | 218 | 225.8 s | - | 76 / 126 |
| | fifo-k1-split3 | 100/100 | 0 | 78 | 213 | 220.1 s | -3% | 79 / 122 |
| | slot-aware-k1-split3 | 100/100 | 0 | 78 | 216 | 218.7 s | -3% | 81 / 125 |

- Long-context mix: largest benefit (-51%), and the baseline fails 6 of 40 tasks by deadline while the method
  completes all 40. (The baseline's makespan is measured over fewer completed tasks, so -51% understates it.)
- Short-context mix: about no benefit (-3%). Contexts are a few hundred tokens, so there is nothing to save.
  This is a "policy provides little benefit" case.

### 6.4 Arrival rates

- 3 s arrivals (queue builds up): sections 6.1-6.3.
- Light load, 20 development tasks, one every 45 s (official runner, 3 identical repeats): makespan 865.7 s
  baseline vs 862.6 s method (arrival-bound, no gain); short p95 10.3 s -> 7.9 s; long p95 64.2 s -> 59.0 s.
  Second "little benefit" case. [rev2] The same early-stop flip as in section 8 occurs here too (102 steps vs 115),
  so the latency numbers of this 20-task run are not equal-work either; the makespan statement is unaffected.
- Same 20 tasks, one every 3 s: 203.8 s -> 130.8 s. **Do not use this as a headline**: see section 8,
  one long task stopped early in the per-slot arms, so part of that gain is less work.
- 140 tasks at 8 s arrivals were only run with an earlier exploratory harness (not the official runner, and with
  66,048 tokens of KV instead of 65,280): makespan 1178.7 s -> 1136.7 s (-3.6%), short p95 16.7 -> 13.7 s,
  long mean 38.6 -> 27.2 s. Usable as supporting evidence only, labelled as such.

## 7. Memory, overhead, fairness

- **GPU memory**: peak 13,600 MiB (method) vs 13,676 MiB (baseline). KV buffer 9180 MiB vs 9216 MiB.
- **KV tokens held in slots**: peak 32K-47K across the three seeds for the method (budget 65,280); never exceeded.
  The baseline shows about 18K because the shared-pool server keeps idle contexts in host RAM instead.
- **Host RAM** [rev2]: server RSS peak 6.7-7.2 GiB (method: 6871.6 / 7058.8 / 7336.4 MiB) vs 9.0-9.1 GiB
  (baseline: 9274.8 / 9264.2 / 9257.4 MiB); the baseline fills its 8 GiB host prompt cache.
- **Policy overhead**: one scheduling decision takes 0.02-0.03 ms on average and at most 0.07 ms (per-run maxima 0.065 / 0.067 /
  0.073 ms for seeds 291 / 292 / 293; logged per request on the AWS runs) [rev2]. Negligible next to request times of about 1 s.
- **Not measured**: the time of the HTTP call that erases a finished task's slot. The log field for it was not
  written. Its cost is included in every makespan above; it just cannot be reported separately.
- **Fairness**: long-task p50 and p95 both improve in every development workload (section 6.1).
- **Anti-starvation rule is active, not decorative** [rev2]: in the method's runs 17%, 17% and 25% of requests
  (seeds 291 / 292 / 293) had waited more than 30 s when they were dispatched, so the "overdue first" rule decides
  a meaningful share of the order. It was not ablated, so its contribution is unknown.

## 8. Quality check: are gains from doing less work?

The course asks to check that gains do not come from skipping tasks, shortening outputs, or lower quality.

- **Work**: steps per run are within about 2% between baseline and method on the 140-task runs
  (512/513/489 vs 500/511/500). All 140 tasks answered in every method run.
- **Correctness**: section 6.1; 3 lost vs 7 won over 420 paired task runs.
- **Known noise source**: about 10 of the development tasks are "knife-edge": the model's choice between
  "call a tool again" and "answer now" flips with tiny numerical differences. Changing the KV layout
  (shared pool vs per-slot) or the arrival order changes which of these flip. The request content is identical
  in these cases (same prompt and cached token counts); only the server's numerics differ.
- **The case we caught**: on the 20-task queued workload, one `longqa` task answered after reading 1 of 14 pages
  in both per-slot arms (15 steps -> 2, wrong answer), while the baseline read all 14. Total steps 116 -> 101,
  correct 15 -> 12. Per step the time dropped 26%, not the raw 36%. The same task read all 14 pages under the
  per-slot layout in a 140-task run, so this is a flip, not something the scheduler does. This is why the
  headline numbers come from the 140-task workloads and three seeds, and why "steps" is reported everywhere.
- Why the per-slot layout changes logits at all with a single request in flight was not investigated.

## 9. Held-out test set

Design. [rev2] Precise statement of what was and was not known when the rule was written (2026-12-09, before
the audited development study of section 6 had produced any result): the method had been developed on development
tasks only; earlier *exploratory* 140-task runs with a separate harness (`explore/pilot/results/stage1/`, night of
12-08) had already been seen for three arms (baseline, per-slot FIFO, slot-aware, plus one discarded variant);
the tuned-baseline arms (`fifo-k2`, `fifo-k4`, active-task caps) and the method's K / cap variants had never been
run; no held-out task had ever been run with any arm. So this is a pre-declared selection rule and a single
held-out evaluation, not a blind pre-registration of the whole method.
- Arms always run: `fifo-k1`, `fifo-k1-split3`, `slot-aware-k1-split3`.
- A tuned baseline is added only if it beat `fifo-k1` by at least 5% makespan on development with all tasks
  completed: `fifo-k2` qualified (-19%). A method variant is added only if it beat `slot-aware-k1-split3`
  by 5%: none did.
- Workloads: all 50 held-out tasks. 3 s arrivals with seeds 291, 292, 293; 8 s arrivals with seed 291. 16 runs.
- Run once. Nothing is tuned afterwards. Scheduler and agent code are unchanged since commit `6906865`
  (`git diff 6906865 095c65d -- scheduler.py slot_policy.py agent` is empty).

### 9.1 Results (16 runs, all audits valid; run once, 2026-12-09 22:05-23:20 PST)

Same columns as section 6.1. "service" = total time the server spent on requests; "saves" = context saves to host
RAM (`grep -c 'saving prompt with length' llama.log`); "mean" = mean task latency, arrival to finish.

**3 s arrivals, 50 held-out tasks (20 gsm8k, 20 hotpotqa, 10 longqa)**

| Seed | Arm | done | fail | correct | steps | makespan | vs baseline | service | saves | mean | short p50/p95 | long p50/p95 | lost/won |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 291 | fifo-k1 | 49/50 | 1 | 31 | 158 | 248.8 s | - | 240.4 s | 141 | 39.3 s | 27 / 44 | 58 / 183 | - |
| 291 | fifo-k2 | 50/50 | 0 | 31 | 150 | 193.4 s | -22% | 289.8 s | 132 | 15.6 s | 10 / 19 | 22 / 87 | 0 / 0 |
| 291 | fifo-k1-split3 | 50/50 | 0 | 31 | 150 | 193.3 s | -22% | 166.4 s | 90 | 17.6 s | 9 / 26 | 28 / 94 | 0 / 0 |
| 291 | slot-aware-k1-split3 | 50/50 | 0 | 31 | 149 | 174.3 s | -30% | 143.6 s | 23 | 15.1 s | 8 / 38 | 23 / 62 | 0 / 0 |
| 292 | fifo-k1 | 50/50 | 0 | 31 | 149 | 230.2 s | - | 192.4 s | 121 | 18.2 s | 11 / 22 | 24 / 99 | - |
| 292 | fifo-k2 | 50/50 | 0 | 31 | 140 | 194.9 s | -15% | 206.3 s | 110 | 11.0 s | 8 / 15 | 11 / 62 | 0 / 0 |
| 292 | fifo-k1-split3 | 50/50 | 0 | 32 | 150 | 210.7 s | -8% | 165.1 s | 75 | 15.9 s | 9 / 21 | 21 / 82 | 0 / 1 |
| 292 | slot-aware-k1-split3 | 50/50 | 0 | 31 | 149 | 204.9 s | -11% | 144.9 s | 17 | 12.8 s | 7 / 16 | 23 / 69 | 0 / 0 |
| 293 | fifo-k1 | 50/50 | 0 | 31 | 150 | 231.6 s | - | 203.1 s | 136 | 16.5 s | 11 / 21 | 23 / 90 | - |
| 293 | fifo-k2 | 50/50 | 0 | 32 | 149 | 221.8 s | -4% | 256.2 s | 122 | 12.3 s | 8 / 13 | 15 / 74 | 0 / 1 |
| 293 | fifo-k1-split3 | 50/50 | 0 | 31 | 158 | 207.6 s | -10% | 166.9 s | 70 | 14.2 s | 8 / 15 | 20 / 75 | 0 / 0 |
| 293 | slot-aware-k1-split3 | 50/50 | 0 | 31 | 158 | 203.0 s | -12% | 152.2 s | 8 | 11.9 s | 7 / 12 | 18 / 60 | 0 / 0 |

**8 s arrivals (light load), seed 291**

| Arm | done | correct | steps | makespan | service | saves | mean | short p50/p95 | long p50/p95 |
|---|---|---|---|---|---|---|---|---|---|
| fifo-k1 | 50/50 | 31 | 149 | 398.2 s | 185.8 s | 109 | 10.6 s | 7 / 11 | 14 / 57 |
| fifo-k2 | 50/50 | 32 | 157 | 397.5 s | 233.6 s | 103 | 11.4 s | 7 / 11 | 14 / 61 |
| fifo-k1-split3 | 50/50 | 31 | 150 | 397.9 s | 149.3 s | 40 | 9.7 s | 6 / 9 | 15 / 52 |
| slot-aware-k1-split3 | 50/50 | 31 | 149 | 397.7 s | 139.6 s | 0 | 9.3 s | 6 / 9 | 14 / 50 |

Other measurements on the held-out runs: GPU peak 13,592-13,600 MiB (method) vs 13,676 MiB (baseline); KV tokens
in slots peak 24K-38K for the method on the 3 s runs and 17K on the 8 s run [rev3] (budget 65,280); policy decision
0.02 ms mean.
The one baseline non-completion (seed 291, `gsm8k-test-0943`) is a truncated model answer (status `failed`,
reason `truncated`), not a timeout: a model-output flip, not a scheduling failure. No arm had a timeout.

### 9.2 What the held-out result says (state it this plainly in the report)

- **Seed 291 is not an equal-work comparison** [rev3, found by the report session's cross-check]. Generated tokens,
  baseline vs method: 7,010 vs 5,644 (+24%) on seed 291; 5,942 vs 5,689 (+4%) on 292; 6,017 vs 5,833 (+3%) on 293
  (`fifo-k2`: 6,012 / 5,472 / 5,648). Of the 1,366 extra baseline tokens on seed 291, 848 are the truncated task
  `gsm8k-test-0943` (1,086 vs 238 tokens), 346 are `gsm8k-test-0448` (3 steps vs 2) and 153 a longqa task
  (15 steps vs 7). At about 21.6 ms per generated token that is roughly 30 s of the 97 s server-time difference.
  **State the held-out gain as: makespan -11% and -12% at matched work (seeds 292, 293), and -30% in the run where
  the baseline did more work (seed 291); server time -25% at matched work (-40% on seed 291).** Do not write
  "-11% to -30%" or "-25% to -40%" without this qualification.
- **Direction holds, size is smaller.** Makespan vs baseline: -30%, -11%, -12% for the method,
  against -40%, -43%, -36% on development. The method has the shortest makespan in 2 of 3 seeds; on seed 292 the
  tuned baseline `fifo-k2` is faster (194.9 s vs 204.9 s; it also made fewer steps there, 140 vs 149).
- **The tuned baseline is competitive here.** `fifo-k2`: -22%, -15%, -4% (mean -14%). On task latency `fifo-k2` and
  the method are close (mean 15.6 / 11.0 / 12.3 s vs 15.1 / 12.8 / 11.9 s); both clearly beat the baseline
  (39.3 / 18.2 / 16.5 s). On this workload we cannot claim the method beats the tuned baseline on makespan or
  latency; we can claim it is at least as good on 2 of 3 arrival orders and uses much less server time.
- **Server time is where the method still clearly wins.** Total service time: -40% (unequal work, see above), -25%, -25% for the method
  (240 -> 144 s, 192 -> 145 s, 203 -> 152 s), while `fifo-k2` uses *more* server time than the baseline
  (+21%, +7%, +26%): it gets its speed from running two requests at once, not from doing less redundant work.
  Context saves drop from 121-141 to 8-23, and "everything else" (service minus prefill minus generation)
  from 33-50 s to about 2 s. [rev3] Unlike on development, the method does **not** reduce recomputation here: it
  computes 100-107K prompt tokens against 90-102K for the baseline (prefill 29-32 s vs 33-39 s). There is little
  displaced context to recompute on this workload, so the whole saving is context movement (saves and "everything
  else"). The context-movement half of the mechanism carries over to unseen tasks; the recomputation half has
  nothing to act on. Method host RSS peak is 1.2-1.7 GiB against 9.0-9.1 GiB for the baseline. Requests that had
  waited more than 30 s at dispatch: 3 / 0 / 0 (the anti-starvation rule is essentially idle here). No held-out
  job was retried: 16 single attempts.
- **Correctness is unchanged**: 31 of 50 in the baseline and in the method for every workload; other arms 31-32.
  Paired lost / won for the method: 0 / 0 in all four workloads. Steps are equal to within 6%
  (158/149/150 baseline vs 149/149/158 method).
- **Light load: no difference in makespan** (397.7 s vs 398.2 s), as on development; service time still -25%.
- **Why the gain is smaller here (our reading, supported but not proven by a controlled run):** the held-out workload
  carries far less long-context work. It has 10 long tasks of 50 (20%) against 40 of 140 (29%); [rev3] five of the ten
  finish in 2 steps and the rest take 6-15 (baseline steps per long task, seed 291: 2,2,2,2,2,6,12,13,14,15), a mean
  of 6-7. The baseline computes only 90-102K prompt tokens in a whole run against 957K-1,271K on development
  (three seeds), so there is about ten times less context to recompute or move. The trace is also short: arrivals
  span 147 s and the baseline needs only 192-240 s of server time, so the queue never gets as deep as on development
  (417 s of arrivals against 834-947 s of server time), and makespan is partly bounded by the arrival window. This matches the
  development finding that the benefit grows with long-context load (section 6.3: -51% for the long mix, -3% for
  the short mix). We did not run a held-out workload at a matched load level, so this explanation is not tested.

### 9.3 Consequence for the headline

The development numbers (-36% to -43%) are for a heavily overloaded, long-context-heavy workload. The honest
headline is a range with its condition: large gains when long-context work queues up (development: about -40%
makespan, long mix -51%), modest gains on the lighter held-out workload (-11% and -12% makespan at matched work, -30% in the one run where
the baseline did more work; tuned FIFO K=2 comparable), none under light load or short contexts. Correctness unchanged throughout.

## 10. Limitations (state these plainly)

- One model, one GPU type, one runtime build. Temperature 0 only.
- Three arrival orders on 140 tasks; one run each. No confidence intervals beyond that.
- Correctness differences of 1-3 tasks are inside the flip noise; we claim "no measurable loss", not "identical".
- 3 slots is tied to the largest context (18K tokens) and the 65K budget. A task that outgrows its 21,760-token
  slot would overflow; there is no handling for that.
- 16 active tasks still compete for 3 slots (163 evictions per 500 requests). The policy reduces, not removes,
  context movement.
- The idle-timeout (20 s), max-wait (30 s) and slot count were set once from the mechanism, not tuned in a sweep.
  The max-wait rule fires for 17-25% of requests and was not ablated.
- Slot-erase cost not logged (section 7). Logit differences between KV layouts not explained (section 8).
- The 8 s-arrival 140-task numbers come from an exploratory harness.

## 11. Where things are

Code (all on `origin/main`):
- `slot_policy.py` - the policy (SlotTable, SlotAwareQueue). `scheduler.py` - `--policy slot-aware --slots N --erase-finished`.
- `scripts/phase2_slot_pilot.py` - builds an experiment spec (arms, workloads, seed, partition).
- `scripts/phase2_plan.py`, `scripts/phase2_experiment.py`, `scripts/run_experiment.py`, `scripts/phase2_metrics.py`
  - D's planner, runner and per-run audit, extended for per-arm server layout and active-task cap.
- `scripts/phase2_slot_results.py` - the result tables in this file.
- Tests: `tests/test_phase2_slot_pilot.py`, `tests/test_slot_policy.py` (`uv run pytest tests -q`: 401 passed, 3 skipped).
- Commits: `2697f0e` (method + pilot), `6906865` (named arms, workloads, seeds, active-task cap, decision timing),
  `095c65d` (held-out option; method files untouched).

Raw data: archived on main in `results/phase2-slot-aware/raw/*.tar.xz` (55 runs; README there has the recompute commands).
The same runs, extracted, are in the untracked local directories below:
- `explore/pilot/results/slot-pilot/` - 20-task pilot, 18 runs.
- `explore/pilot/results/slot-study/dev140-s291|s292|s293/`, `.../mixes-s291/` - 21 development runs.
- `explore/pilot/results/slot-study/test-s291|s292|s293/` - 16 held-out runs (`test-s291` holds two traces:
  `mixed-queued-r0` at 3 s and `mixed-light-r0` at 8 s).
- Each run directory has `summary.json` (D's analysis), `scheduler.jsonl`, `events.jsonl`, `task_events.jsonl`,
  `llama.log`, `memory.jsonl`, `gpu.jsonl`, `trajectories/`.

Reproduce the development tables:

    uv run python -m scripts.phase2_slot_results --results \
      explore/pilot/results/slot-study/dev140-s291/results explore/pilot/results/slot-study/dev140-s292/results \
      explore/pilot/results/slot-study/dev140-s293/results explore/pilot/results/slot-study/mixes-s291/results

    uv run python -m scripts.phase2_slot_results --results explore/pilot/results/slot-pilot/results

    uv run python -m scripts.phase2_slot_results --results \
      explore/pilot/results/slot-study/test-s291/results explore/pilot/results/slot-study/test-s292/results \
      explore/pilot/results/slot-study/test-s293/results

Add `--json` for machine-readable rows (for figures).

## 12. Course requirements checklist (`docs/project_description.md`)

| Requirement | Where it is covered |
|---|---|
| Policy motivated by Phase 1 / measurements | Section 5 (time breakdown, swap cost, Yijun's negative result) |
| Compare against FIFO | 6.1 |
| Compare against best fixed-concurrency baseline selected on development | 6.2 (`fifo-k2`), carried to the test set |
| Cache-aware design vs a simple fixed cache policy | 6.2, 6.3 (`fifo-k1-split3`) |
| Changing arrival rates | 6.4 |
| Changing workload mixes | 6.3 |
| Cases where the policy provides little benefit | 6.3 short mix, 6.4 light load |
| Completed tasks, median and tail latency, throughput, peak memory, failure rates | 6.1-6.3, 7 |
| Gains not from skipping tasks / shorter outputs / lower quality | 8 |
| Policy overhead | 7 |
| Long tasks unfairly delayed? | 6.1, 7 |
| Scheduler, runner, raw measurements, analysis scripts | 11 |
| Explain the memory bottleneck; one policy understood well | 5, 6.2 |

## 13. What this file does not cover

- Phase 1 results and how they lead into Phase 2 (see `phase1/`, `docs/aws_validation_results.md`,
  `role_d/phase1_review.md`, and the Phase 1 report PDF the user has).
- Teammates' Phase 2 work (request-level KV admission, working-set gate, adaptive K, restore credit): see
  `role_d/status.md`, `results/phase2-role-d-optimization/README.md`, `results/phase2-d-development-20261207/README.md`,
  `role_b/`, `results/phase2-profile-optimization/`. Their own conclusion was that none of those candidates beat
  FIFO K=1 under the team's selection gate. How much of that belongs in the report is the user's call.
- An existing English LaTeX draft by role D: `role_d/report/main.tex` (`draft.pdf`). Whether to build on it or
  start a new document is the user's call.
