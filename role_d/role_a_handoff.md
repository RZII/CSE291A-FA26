# A: working-set gate integration

The production factory is `agent.working_set_gate:WorkingSetGate`. D's
open-loop runner owns the FIFO waiting queue and supplies `working_set_budget`;
the gate reserves B's initial-context plus remaining-growth estimate when a
task starts. On `request_prepared` it updates the estimate using the measured
input count and B's estimate for that step. Tool waits remain active. Completion,
failure, cancellation and timeout release the reservation. An oversized task
may run alone; a running task is not stopped if its estimate grows over budget.

If token counting fails, the gate records `input_count_unavailable` and retains
the greater of the prior estimate and the table's estimate for that step. This
does not establish an upper bound on the actual context. Inspect `count_error`
in the agent event log; missing counts must not be interpreted as zero or as
evidence that memory usage fits. The working-set budget is in estimated tokens,
not measured KV memory, and is distinct from the scheduler's request budget.

For D's matrix spec, add the following component, replacing the paths and hashes
with those of the actual checked-in source and approved growth table. The budget
is supplied by the experiment selection, not this component configuration:

```toml
[components.task_gate]
kind = "production"
factory = "agent.working_set_gate:WorkingSetGate"
path = "../agent/working_set_gate.py"
sha256 = "<source-sha256>"

[components.task_gate.inputs]
growth_table_path = { path = "../role_b/growth-historical.json", sha256 = "<growth-table-sha256>" }
```

Paths are relative to the spec. The example growth table is a historical,
unfrozen pilot (`pilot_only=true`); do not use it as a formally approved
development estimate. C's split must be approved and B must rebuild and freeze
the table from that development data before formal tuning. Coordinate the
complete production spec and provenance with D; see [integration](integration.md).

Run the integration and regression tests from the repository root:

```bash
uv run pytest -q tests/test_working_set_gate.py tests/test_part_b_scheduler.py \
  tests/test_growth.py tests/test_adaptive_k.py tests/test_phase2_open_loop.py \
  tests/test_phase2_cancellation.py
```

The joint automated check uses a controlled local HTTP runtime and the
production A gate, B controller and D open-loop runner. A separate local
Qwen3-4B Q8_0 smoke run used the actual model, a historical pilot table and an
intentionally small 500-token task budget: two legacy GSM8K tasks completed
correctly, with the second waiting until the first finished; all four requests
produced B controller feedback. K stayed at 2; this run does not demonstrate a
K adjustment or a performance improvement. The legacy task IDs
`gsm8k-test-0002` and `gsm8k-test-0028` are previously observed and must be
excluded from any held-out test split. Neither this run nor its budget is a
formal tuning result.
