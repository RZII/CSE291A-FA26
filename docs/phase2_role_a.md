# Phase 2 A: task-level admission prototype

This branch adds an optional FIFO task gate to the existing closed-loop runner.
It limits the sum of estimated working sets of started, unfinished tasks.
The estimate is the llama.cpp input-token count plus a fixed growth allowance;
it is not physical memory usage. Tool waits retain the reservation. An
oversized task can run alone, and active tasks are not terminated when their
estimates grow beyond the budget.

The gate is off by default. It requires a llama.cpp server exposing
`/v1/chat/completions/input_tokens`. A counting failure is reported rather than
replaced with zero. See `task_gate.jsonl` for decisions, and
`task_lifecycle.jsonl` for task arrivals and results.

## Development sweep

Preview without running inference:

```bash
uv run python -m scripts.run_task_gate_sweep gsm8k:0-2 \
  --out logs/task-gate-dev --budgets 32768 49152 65536 \
  --growth-tokens 4096 --tokenizer-url http://127.0.0.1:8080 \
  --agents 4 --repeats 3
```

Add `--execute` to run the baseline and budget variants sequentially. Ensure
the tasks are in the development split and obtain approval before using paid
resources. The example values are not tuned. Set `llm.base_url` consistently
across variants, and point `--tokenizer-url` at the llama.cpp server, not a
proxy lacking the token-count endpoint.

```bash
uv run python -m scripts.compare_task_gate --sweep logs/task-gate-dev
uv run pytest tests/test_task_gate.py tests/test_task_gate_runtime.py \
  tests/test_task_gate_sweep.py tests/test_compare_task_gate.py
```

The comparison reports each run and repeat means; it does not select optimal
parameters. It checks task order and runner settings but cannot verify that
hardware, model or external server settings stayed fixed.

## Local smoke test (2026-12-02)

On an Apple M4 with 24 GB RAM, llama.cpp build 11669 (`620d2225c`) and
Qwen3-4B-Instruct-2507 Q8_0, a single closed-loop run used two GSM8K
development tasks, two agents, a logical gate budget of 500 tokens and a
256-token fixed growth allowance. Server settings were `-c 8192 -np 2 -kvu
--cache-ram 0`. Both tasks completed correctly in 22.5 seconds total. Their
initial estimates (522 and 515 tokens) individually exceeded the deliberately
small budget, so each ran alone via `oversize_single`; the second waited
approximately 13.3 seconds for admission. Token estimates were updated before
subsequent requests. This verifies a real-model edge case, not normal-budget
admission, performance gains, AWS timing, or parameter selection.

Selected raw gate and task lifecycle records are in
`results/phase2-a-local-smoke-20261202/`. They contain task IDs and timing,
not the full prompts or responses.

## Integration limitations

This prototype targets the current `main` runner, not the team's newer B/D
branches. It does not yet implement their open-loop admission interface or B's
growth estimates and adaptive K. It does not measure peak memory, run formal
fixed-K or workload-mix comparisons, or provide an end-to-end deadline for
queued tasks. Reconcile interfaces with those branches before formal Phase 2
experiments; do not treat this smoke test as a final evaluation.
