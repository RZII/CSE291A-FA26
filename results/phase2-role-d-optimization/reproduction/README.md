# Verify and reconstruct

From the v1 evidence directory run `sha256sum -c release.sha256` and `python3 reproduction/verify_release.py`. This verifies the 90 formal and 24 supplementary entries, the original supplemental plan/design checksums and the 12 recovered rows. It does not require AWS, task payloads or private archives.

For raw-result reconciliation, obtain the relevant archived batch via Role D, check it against `raw-archive-index.json`, and extract in a private directory. Use the recorded source revision with `python -m scripts.phase2_metrics run /path/to/completed-attempt` for each attempt listed in `runs.csv`. The attempt path is relative to its matrix results directory. Use the published historical baseline and tuning packages for the original 90 rounds. The command below replays the already completed elastic analysis and reads no held-out manifest. It requires the private directory roots and the repository's original development inputs.

```bash
PYTHONPATH=/path/to/checkout-of-76e52d7 python reproduction/recompute_elastic.py \
  /path/to/54-run-results /path/to/36-run-results \
  /path/to/adaptive-backfill-results /path/to/elastic-results /path/to/output.json
```
