# Executed 18-round development matrix

The original L4 instance ran six matched traces under each of FIFO K1, original elasticity and Restore Credit. The interleaved plan contains three light and three queued traces, each with 20 tasks. All 18 rows are completed in the [final matrix state](matrix-state.json). The observed CUDA KV pool was shared across eight slots, with 65,536 context tokens and an 8,192 MiB host prompt cache. The batch used Qwen3-4B-Instruct-2507 Q8_0 and the pinned llama.cpp build and model hashes in the plan.

| Artifact | Purpose |
| --- | --- |
| [plan.json](plan.json), [plan.sha256](plan.sha256), [diagnostic.toml](diagnostic.toml) | Exact serialized executed plan, file digest and input configuration. Host filesystem paths identify execution provenance. |
| [independent-results.json](independent-results.json), [independent-v2.py](independent-v2.py) | Audited per-round metrics, load means, gate outcomes and the offline recomputation script. |
| [paired.csv](paired.csv) | Restore Credit minus each control, paired by arrival rate, replicate and trace SHA-256. |
| [quality-gate-evidence.json](quality-gate-evidence.json) | Production gate comparisons with same-batch FIFO and the retained diagnostic decision. |
| [raw-archive-index.json](raw-archive-index.json), [private-archive.sha256](private-archive.sha256) | Checksums for all 18 raw round archives, final batch metadata archive and private storage contents. Raw files remain with Role D. |

Design SHA-256 is `ef0226f935768827d2f99a7c8b4b6217c5a65fde18acc75185f114902bb0a407`. Plan-file SHA-256 is `776e2d334e66ab79343bee2effc9ae677856479baffad475ed9c204d094060d6`. Check the exact plan with `sha256sum -c plan.sha256` in this directory.

For offline reproduction, obtain a copy of the private archive from Role D, check it against `private-archive.sha256` from the archive root, then copy the published `independent-v2.py` into a working copy of the archive. From the executed checkout at `efba2f9e968dd730107bb53301e4be36d281eb37`, use its Python 3.14 environment with the original shared data files and development manifest. The environment variable `CSE291_DATA_DIR` defaults to `data` relative to the working directory. The script checks the exact plan, checks the development manifest, verifies each round archive, re-audits recorded answers and recomputes metrics from raw events. It runs offline and writes JSON, CSV and Markdown into the working copy.

```sh
PYTHONPATH="$PWD" python -B /path/to/working-copy/independent-v2.py
```
