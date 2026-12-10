# Phase 2: slot-aware scheduling with per-slot KV (raw runs and tables)

55 audited GPU runs on AWS g6.2xlarge / NVIDIA L4, llama.cpp build 11669 (`620d2225c`),
Qwen3-4B-Instruct-2507 Q8_0, temperature 0. All run with `scripts/phase2_experiment.py`; every run's audit is valid.

| Archive (`raw/`) | Split | Workload | Arms | Runs |
|---|---|---|---|---|
| `slot-pilot.tar.xz` | development | 20 tasks; 45 s and 3 s arrivals; 3 repeats | baseline, per-slot FIFO, slot-aware | 18 |
| `dev140-s291.tar.xz` | development | 140 tasks, 3 s arrivals, seed 291 | 11 arms (FIFO K=1/2/4, active-task caps, per-slot FIFO, slot-aware K=1/2/3 and caps) | 11 |
| `dev140-s292.tar.xz`, `dev140-s293.tar.xz` | development | same 140 tasks, other arrival orders | baseline, slot-aware | 2 + 2 |
| `mixes-s291.tar.xz` | development | 40 long tasks at 3 s; 100 short tasks at 1 s | baseline, per-slot FIFO, slot-aware | 6 |
| `test-s291.tar.xz` | held-out | 50 tasks at 3 s and at 8 s, seed 291 | baseline, FIFO K=2, per-slot FIFO, slot-aware | 8 |
| `test-s292.tar.xz`, `test-s293.tar.xz` | held-out | 50 tasks at 3 s, other arrival orders | same four | 4 + 4 |

Arm names: `<fifo|slot-aware>-k<concurrent requests>[-split3 = one KV region per slot, 3 slots][-a<max active tasks>]`.
`fifo-k1` is the baseline (shared 65,536-token KV pool, 8 slots). `slot-aware-k1-split3` is the method
(3 x 21,760 tokens, `slot_policy.py`).

The held-out runs were made once, after the method and the four arms were fixed on development. The scheduler and
agent code are identical for all dev140 / mixes / test runs (`git diff 6906865 095c65d -- scheduler.py slot_policy.py agent`
is empty); the pilot ran at `2697f0e`, before per-request decision timing was added.

## Files

- `tables.txt`: every result table, as printed by `scripts/phase2_slot_results.py`.
- `rows.json`: the same, one JSON row per run (for figures).
- `raw/*.tar.xz`: complete run directories (spec, plan, per-run `summary.json`, `scheduler.jsonl`, `events.jsonl`,
  `task_events.jsonl`, `llama.log`, `memory.jsonl`, `gpu.jsonl`, `trajectories/`). `SHA256SUMS` covers them.

## Recompute the tables from the raw logs

```bash
(cd results/phase2-slot-aware/raw && shasum -a 256 -c ../SHA256SUMS)
mkdir -p work/slot-aware
for f in results/phase2-slot-aware/raw/*.tar.xz; do tar -xJf "$f" -C work/slot-aware; done
uv run python -m scripts.phase2_slot_results --results work/slot-aware/*/results
```

The output should equal `tables.txt` (table order may differ). `work/` is git-ignored.

## Rerun on a GPU host

```bash
uv run python -m scripts.phase2_slot_pilot --model-file <gguf> --image-id <ami> --repeats 1 \
  --scenario mixed-queued=mixed,queued,3.0,50,50,40 --arms fifo-k1,fifo-k2,fifo-k1-split3,slot-aware-k1-split3 \
  --out <dir>/spec.toml
uv run python -m scripts.phase2_experiment plan --stage pilot --spec <dir>/spec.toml --plan <dir>/plan.json
uv run python -m scripts.phase2_aws_prepare record-approval --plan <dir>/plan.json --out <dir>/results \
  --file <dir>/approval.json --approved-by <name> --minutes <n> --hourly-usd <price>
uv run python -m scripts.phase2_experiment run --stage pilot --spec <dir>/spec.toml --plan <dir>/plan.json \
  --out <dir>/results --approval <dir>/approval.json --llama-server <llama-server> --model-file <gguf> --resume
```

Add `--seed 292` for another arrival order and `--partition test --scenario mixed-queued=mixed,queued,3.0,20,20,10`
for the held-out split. Each archive's `spec.toml` is the exact spec that was run.

## Known gaps

- The time of the HTTP call that erases a finished task's slot was not written to the log (`policy_erase_ms` is absent).
  It is included in every makespan.
- D's `summary.json` field `cache.cache_transfers.cache_saves` undercounts saves in the shared-pool arms; count them
  with `grep -c 'saving prompt with length' llama.log`.
- At temperature 0 repeated runs give identical answers and step counts; timing varies by about 1%.
