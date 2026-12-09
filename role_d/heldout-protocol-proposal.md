# Phase 2 held-out evaluation · proposed protocol amendment

**Pending team approval.** Development is closed after 132 GPU rounds. No AgentGate configuration passed all original development gates, so the original four-arm final comparison has no eligible AgentGate configuration to freeze. The Restore Credit release documents this outcome. [Development gate evidence](../results/phase2-role-d-restore-credit/gpu/quality-gate-evidence.json)

## Minimum change

Record one explicit protocol amendment allowing a **baseline-only held-out evaluation** of the already selected FIFO K1. Its purpose is to estimate baseline performance on unseen data. Retain the original thresholds and selection record, and report AgentGate's development rejection in the final report. If the team needs a held-out request-KV reference, add the already selected fixed request-KV baseline as a predeclared secondary paired arm. Choose the baseline scope before any held-out access.

Keep the audited held-out membership, open-loop arrival design, agreed replicate count, deterministic interleaving, model and runtime pins, task timeouts and scoring rules. Freeze the revised matrix, question, endpoints and reporting scope under a separate protocol identifier. The held-out run requires an independently recorded plan hash and separate GPU and budget approval. Publish complete per-run evidence and report the reduced matrix scope.

## If the team needs an AgentGate comparison

A separate descriptive evaluation would require explicit approval of a different question and a predeclared, fixed AgentGate arm, such as the exact evaluated Restore Credit arm. Record the development gate failures before execution. Preserve the gates and characterize any held-out comparison as descriptive evidence about a configuration that failed development acceptance. The development selection status and original four-arm freeze remain unchanged. Any revised runner or importer would need its own implementation review after approval.

The team decision is to approve baseline-only scope, approve a separately designated descriptive study, or conclude with the development results. The current held-out status is pending. No held-out evaluation is authorized by this document or by the v2 results tag.
