# Restore Credit · final development evidence (v2)

**GPU verification completed. Restore Credit failed the full development quality gates and did not beat same-batch FIFO K1.** Development mechanism optimization is closed after **132 GPU rounds**. A Phase 2 held-out evaluation remains pending team approval of a revised protocol.

- [English report text, core comparison tables and slide figures](report-and-slides.md)
- [132-round development index](development-runs.csv) and [frozen v1 evidence for the first 114 rounds](../phase2-role-d-optimization/)
- [Executed plan and provenance, independent recomputation and paired differences](gpu/README.md)
- [Proposed held-out protocol amendment](../../role_d/heldout-protocol-proposal.md)

| Development evidence | Rounds | Executed revision |
| --- | ---: | --- |
| Original formal baseline sweep | 54 | `6aa12304b4514763f9f54b4d543aec19ef714c24` |
| Original formal tuning | 36 | `0377daed153a60d8b2f8fa171a2f7bee07262de9` |
| Supplementary strict K=1 diagnostic | 6 | `3892e036a5eea0fe8f20237e5a98c4260c114b84` |
| Supplementary bounded backfill at K=1 | 6 | `805a2fe5b5f8139c5d5c59f5f716e0fe997d672b` |
| Supplementary Adaptive K backfill and original elasticity | 12 | `76e52d701f2a1ec0fa1b56cd3424652e68602b93` |
| Final supplementary matched FIFO, original elasticity and Restore Credit comparison | 18 | `efba2f9e968dd730107bb53301e4be36d281eb37` |

The first two rows comprise **90 original formal rounds**. The remaining rows comprise **42 supplementary diagnostics and mechanism evaluations**. The indexed rounds span different policies and revisions. Use the last 18 rounds for direct comparisons involving Restore Credit.

## Candidate record

The existing `phase2-role-d-optimization-v2-candidate` tag records the pre-GPU candidate. The code was ported from `ae0bcef8827ed3678136e314f34cb320bec1b761` onto v1 in `5eab96de08bd632f10ce95dfd7c6b311700cdcc1`. It caps total outstanding tool-wait reservation discounts at 6,554 tokens and returns credit immediately at restoration. The request-level KV admission and bounded backfill rules are unchanged.

Historical pre-GPU materials remain available in the [offline attribution and contingency migration notes](attribution-and-migration.md), [candidate preview](paired-plan-preview.json), [patch](restore-credit.patch) and [12 targeted passing tests](test.log). The completed GPU batch used the restored original instance. The migration contingency was superseded. The final evidence tag identifies a results release. The executed source SHA above identifies the code used for all 18 runs.
