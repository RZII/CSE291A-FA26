# Restore Credit · development candidate (v2)

**Local tests and simulation only. No GPU performance measurements exist for this candidate.** Stable GPU evidence remains in [v1](../phase2-role-d-optimization/) and is attributed to the original code revisions. The implementation was ported unchanged from local commit `ae0bcef8827ed3678136e314f34cb320bec1b761` onto the stable release; the published code commit is `5eab96de08bd632f10ce95dfd7c6b311700cdcc1`.

This candidate caps total outstanding elastic discounts at 6,554 tokens using the existing request-budget headroom. Tool completion returns credit immediately. The original request-level admission and bounded backfill rules remain in use. Less restoration exposure is the design objective. Throughput, tail latency and quality gates on real GPUs remain unverified.

- [Offline attribution and migration requirements](attribution-and-migration.md), with [sanitized offline metrics](attribution-metrics.json) and [concurrency diagnostics](concurrency.json).
- [Code patch](restore-credit.patch). For the standalone zero-context patch apply from the v1 source with `git apply --unidiff-zero`. The v2 branch already contains the change.
- [12 targeted tests passed, 19 deselected](test.log). Tests used a synthetic loopback backend and production request scheduler. See `tests/test_restore_credit.py`.
- [18-round paired development preview](paired-plan-preview.json). FIFO K1, original elasticity and Restore Credit run six matched traces each. This portable projection of the local metadata preview excludes filesystem bindings. Before a GPU run, regenerate the formal plan on the approved host, record its hash and runtime fingerprints, and obtain timed budget authorization. No AWS provisioning or execution is part of the release.
