# Phase 2 Part B: request concurrency and context growth

This implementation builds on `phase2-role-d` at `763fd59`. It supplies B's
production controller and development-data growth estimates. A's task gate and
C's final manifests/parameter selection remain separate components.

## Adaptive request concurrency

Use the existing scheduler interface:

```bash
uv run python scheduler.py --policy kv-admission --kv-budget 65536 --k 2 \
  --adaptive-k agent.adaptive_k:AdaptiveKController \
  --adaptive-config '{"initial_k":2,"min_k":1,"max_k":4,"reuse_low":0.4,"reuse_high":0.7,"window_requests":20}'
```

The defaults are engineering starting points, not selected final parameters.
`reuse_low`/`reuse_high` also accept the proposed 0.60/0.85 pair. Optional
`long_context_tokens=8192`, `min_long_samples=5`, and
`consecutive_windows=2` are configurable and must be frozen with the experiment.

- Count dispatched, noncancelled request terminals in nonoverlapping windows.
  Queue rejection, expiry before dispatch and client cancellation do not advance
  the request count. Dispatched failures are counted and logged.
- Eligible reuse samples are continued requests (`step_id > 1`) with at least
  `long_context_tokens` input tokens. There is no dataset-name scheduling rule.
  Reuse is `sum(cache_n) / sum(cache_n + prompt_n)`, with at least five valid
  samples per window. A measured zero remains a valid zero.
- Parsed context overflow immediately lowers future K by one, down to `min_k`.
  Active requests keep their reservations and continue. The scheduler reports
  the early stream signal separately from the later terminal callback so the
  same overflow does not lower K twice.
- Two consecutive valid low-reuse windows lower K. Two consecutive clean,
  high-reuse windows can raise K if there is a backlog and the next known
  reservation fits the request soft budget.
- With too few eligible long samples, two clean windows can use the separate
  sparse-workload increase path. Missing or malformed long-request telemetry
  disables that fallback as well as reuse feedback. Unknown backlog/budget
  values never become zero. A failed-request window cannot raise K; this is a
  conservative safeguard against treating transport failures as healthy load.
- Changes affect subsequent admissions. The existing FIFO request reservations,
  oversize/unknown solo paths, cancellation handling and token budget still apply.

Every callback records counts, exclusions, ratio, streaks, overflow/failure
counts, queue/budget observations, configuration and the reason for holding or
changing K. See `policy_feedback`, `policy_feedback_window`, and the separate
overflow signal in `scheduler.jsonl`. These are estimates and observations, not
measurements of allocator free space.

## Growth estimates for A

`agent.growth.GrowthEstimator` reads a precomputed JSON table. A can load the
hashed file through `components.task_gate.inputs` and call:

```python
from agent.growth import GrowthEstimator

growth = GrowthEstimator.load(growth_table_path)
estimate = growth.lookup(task_type, step, current_context_tokens=input_tokens)
# estimate['growth_tokens'], estimate['estimated_working_set_tokens']
```

Before the first prompt is known, omit `current_context_tokens` to use the
development initial estimate. Runtime lookup never reads this task's future
trajectory, generated answer, tool results or test outcomes.

Fitting requires an explicit development allowlist and explicit event files.
It rejects other task IDs and conflicting types before fitting. Only complete,
answered trajectories with complete token/decode observations contribute.
Remaining growth includes future input contexts and generated tokens, including
the final answer. A recorded output cap can conservatively replace a missing
decode count; otherwise that trajectory is excluded with a reason.

Repeated executions contribute a maximum per unique task and step, followed by
the nearest-rank p90 across unique tasks. This is a p90 of observed successful
complete trajectories, not an upper bound on unseen or censored task growth.
The table reports excluded trajectories, unique samples and all input hashes.
Insufficient samples, unknown types or unknown steps use an explicit fallback
of 32,768 tokens, raised to a larger observed value where applicable.

`historical-development.json` permits the first ten previously observed tasks
of each type for this engineering pilot. It is deliberately **not frozen** and
does not claim C's source/overlap audit is complete. Its generated growth table
is marked `pilot_only=true`.

To reproduce `growth-historical.json`, expand only the two historical development
groups from the published archive. Supply all three short-task event files and
all nine `aws_phase2_dev` event files:

```bash
mkdir -p work/part-b-history
tar -xzf results/aws-validation-20261030/raw-logs.tar.gz \
  -C work/part-b-history logs/aws_representative_short logs/aws_phase2_dev
sources=()
for events in work/part-b-history/logs/*/*/events.jsonl; do
  sources+=(--events "$events")
done
uv run python -m scripts.phase2_growth \
  --development-manifest role_b/historical-development.json --allow-unfrozen \
  "${sources[@]}" \
  --output work/part-b-growth.json
```

A frozen development manifest is
required by default; `--allow-unfrozen` explicitly labels historical pilot data.
Replace the pilot table with C-approved development inputs before formal tuning.

## Local and AWS checks

```bash
uv run pytest -q tests/test_adaptive_k.py tests/test_growth.py \
  tests/test_part_b_scheduler.py tests/test_part_b_plan.py tests/test_part_b_audit.py
uv run pytest -q -rs
```

The HTTP integration tests use a controlled local backend and the production
controller/scheduler. They verify overflow, changing K without interrupting
active requests, request-budget enforcement, and cancelled/undispatched feedback.
Synthetic tests establish rule correctness; they are not model performance data.

`experiments/phase2_part_b_pilot.toml` defines a paired fixed-K=2/request-only
adaptive-K engineering pilot on 14 previously observed tasks (10 LongQA and
four short tasks). It uses the same arrival trace and GPU resources for both
policies. It does not require or impersonate A's production task gate and cannot
be relabelled as a tuning/final matrix. Follow D's AWS preparation/run workflow,
pin this controller as `components.adaptive_k`, and run stage `pilot`.

The B-specific audit replays the recorded controller signals and terminals,
checks the recorded source hash and allowlist, and applies the already-fitted
growth table to real `request_prepared` events. It does not fit on the pilot's
new outcomes. Full D audits separately verify grading, lifecycle, sampling and
backend drain. See `aws_validation.md` for the actual run and its limits.

```bash
uv run python -m scripts.phase2_part_b_audit --run "$ADAPTIVE_RUN" \
  --growth-table role_b/growth-historical.json \
  --development-manifest role_b/historical-development.json --allow-unfrozen \
  --require-feedback-windows 2 --require-k-changes 1 --check-metrics \
  --output work/part-b-audit
```
