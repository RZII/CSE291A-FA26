# Phase 2 report

`main.tex` -> `main.pdf` (English, two-column Letter, about 6 pages of body plus the held-out table, references and
a short appendix). Numbers come from `phase2_facts.md` (source of truth, owned by the experiment session) or from
`data/runs.json`, which `make_figures.py` recomputes from the raw run logs.

## Build

From the repository root:

```bash
uv run --group analysis python report/make_figures.py
```

```bash
cd report && latexmk -pdf main.tex
```

The first command needs the raw runs under `explore/pilot/results/slot-study/`, or pass another directory as its
argument after extracting `results/phase2-slot-aware/raw/*.tar.xz` there. It writes `data/runs.json` and `figures/{breakdown,arms,latency_cdf}.pdf`.

## Where each number comes from

| In the report | Source |
|---|---|
| Tables 2, 3, 4 | facts 6.1, 6.2, 6.3; same values from `uv run python -m scripts.phase2_slot_results --results <dirs> --json` (saved as `data/dev_rows.json`) |
| Fig. 1, time split, computed / reused prompt tokens, saves / restores | facts 5; `data/runs.json`: `service_s`, `prefill_s`, `generation_s`, `other_s`, `prompt_tokens_*`, `cache_saves`, `cache_loads` |
| Saves per run (477 for the baseline, not the 63 in facts 5) | `grep -c 'saving prompt with length' <run>/llama.log`; `data/runs.json`: `cache_saves` |
| Resident / displacing requests, requests that waited over 30 s | `data/runs.json`: `requests_resident`, `requests_displacing`, `requests_waited_over_30s` (from `scheduler.jsonl`) |
| Task shape (steps and final context per task type) | request rows of the seed-291 baseline run (`analyze_run`), see hand-over notes |
| Ranges across seeds (prompt processing, movement, generated tokens) | `data/runs.json`, rows `dev140-s291/292/293` |
| Table 5, section 5.6 (held-out) | facts 9; `uv run python -m scripts.phase2_slot_results --results <test dirs> --json` (saved as `data/test_rows.json`); `data/runs.json` rows `test-s29x` |
| All-task p50 / p95 | facts 6.1; `data/runs.json`: `all_p50`, `all_p95` |
| Memory, decision time | facts 7; `data/runs.json`: `gpu_peak_mib`, `kv_tokens_peak`, `host_rss_peak_mib`, `decision_ms_*` |
| 20-task numbers (light load, the caught case, repeat determinism) | facts 6.4, 8; `data/pilot_rows.json` |
| 8 s arrivals on 140 tasks (exploratory) | facts 6.4 only |
| Swap cost 73 / 22 ms per 1K tokens | facts 5 (`explore/pilot/stage0.py`) |
| Phase 1 paragraph | `phase1/report.md` sections 2.1, 2.5, 3, 4.1, 4.2 |
| Service time per request at K = 1, 2, 4; shared-pool retention (498 s vs 202 s) | `results/phase2-profile-optimization/README.md` |
| Section 6, alternatives | `results/phase2-d-development-20261207/README.md`, `results/phase2-role-d-optimization/README.md`, `results/phase2-role-d-restore-credit/report-and-slides.md`, `results/phase2-profile-optimization/README.md` |

## Still open

No placeholders are left in `main.tex`. Held-out numbers (Table 5 and section 5.6) come from facts section 9 and
from `data/runs.json` rows `test-s291/292/293` (`service_s`, `cache_saves`, `all_mean`, `short_*`, `long_*`,
`host_rss_peak_mib`, `requests_waited_over_30s`); lost / won from `data/test_rows.json` (`correct_tasks`).
