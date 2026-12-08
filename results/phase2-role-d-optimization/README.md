# Role D · Frozen development results (v1)

The stable release covers **114 completed development-set GPU rounds**. The original 90 formal rounds established the FIFO and request-KV baselines (54) and tuned the Adaptive K/A+B configurations (36). Formal tuning yielded no eligible configuration and no final freeze. The 24 supplementary diagnostic rounds cover strict task admission at K=1, bounded backfilling at K=1, Adaptive K with bounded backfilling, and the original elastic tool-wait reservation, six rounds per arm. Each diagnostic arm replays three light and three queued traces. No held-out evaluation was performed.

| Batch | Rounds | Code used |
| --- | ---: | --- |
| Formal development baseline | 54 | [`6aa1230`](https://github.com/RZII/CSE291A-FA26/commit/6aa12304b4514763f9f54b4d543aec19ef714c24) |
| Formal tuning | 36 | [`0377dae`](https://github.com/RZII/CSE291A-FA26/commit/0377daed153a60d8b2f8fa171a2f7bee07262de9) |
| Strict K=1 | 6 | [`3892e03`](https://github.com/RZII/CSE291A-FA26/commit/3892e036a5eea0fe8f20237e5a98c4260c114b84) |
| Bounded K=1 backfill | 6 | [`805a2fe`](https://github.com/RZII/CSE291A-FA26/commit/805a2fe5b5f8139c5d5c59f5f716e0fe997d672b) |
| Adaptive backfill and original elasticity | 12 | [`76e52d7`](https://github.com/RZII/CSE291A-FA26/commit/76e52d701f2a1ec0fa1b56cd3424652e68602b93) |

The archived source commits, rather than the documentation commit, identify the executed code. The original formal artifacts remain in the [baseline](../phase2-d-development-20261207/) and [tuning](../phase2-c-tuning-20261207/) releases. For the supplemental rounds see the [exact plans and configs](plans/), [plan and source index](plan-index.json), [114-round index and metrics](runs.csv), and [raw archive inventory](raw-archive-index.json). The five complete raw archives were rechecked against their original SHA-256 files and remain in private Role D storage. No original paths, account records, credentials, API keys or model weights are needed in the public handoff.

## Observed diagnostic outcomes

- At K=1 under queueing, bounded backfill reduced short-task p95 from 86.41 s to 80.01 s and mean short entry wait from 28.44 s to 18.14 s. Correctness stayed at 46/60 and correct throughput at 4.413 → 4.397/min. The p95 remained above the frozen FIFO ceiling of 28.92 s. [Independent K1 replay](k1-paired-recomputation.json)
- With Adaptive K under queueing, bounded backfill reduced short p95 from 75.25 s to 66.26 s relative to the historical strict gate. Original elasticity reduced it further to 25.64 s and short entry wait from 14.66 s to 0.45 s. Correct throughput fell from 4.009 to 3.545/min, below fixed FIFO at 4.393/min. The two new arms had 120 completions each and answered 89 and 90 correctly across both loads. No long task timed out.
- The two new arms failed the full frozen quality gates. The elastic arm passed queued short p95 and long timeout checks but missed the queued correct-count gate. In light load it also missed short p95 and correct count. Restoration exceeded the 65,536-token logical working-set budget 140 times and reached 144,349 tokens. All 1,322 measured request-level admissions respected their KV limit. The logs do not independently establish cache eviction or per-prefix recomputation. [Independent elastic metrics](elastic-independent-results.json)

## EBS recovery and verification

Recovered the two final arms from a read-only snapshot-derived EBS volume. The original archive passed both volume-side and local checksum verification. Both plan file digests matched the values recorded before recovery. The recovered matrix and attempt states confirmed 6/6 in each arm and process exit 0. Independent reanalysis also re-scored the recovered task outcomes. No experiment was repeated to recover these files. [Recovery evidence](recovery-integrity.json) · [Original plan file hashes](elastic-formal-plans.sha256) · [Design hashes](elastic-design.sha256)

The published diagnostic plans and TOMLs preserve their original serialized bytes; filesystem bindings are execution provenance and need to be rebound on a different host. See [reproduction](reproduction/README.md). The historical test evidence recorded 107 relevant tests for the K diagnostic, 296 passed and 2 skipped for bounded backfill, plus 8 targeted tests for original elasticity. Publication checks only inspect delivery integrity and do not substitute candidate results for stable evidence.
