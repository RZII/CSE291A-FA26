"""Verify the public development index without loading dataset payloads."""
import csv
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

root = Path(__file__).resolve().parents[1]
plans = json.loads((root / 'plan-index.json').read_text())
with (root / 'runs.csv').open() as stream:
    rows = list(csv.DictReader(stream))
assert len(rows) == len({(r['batch'], r['job_id']) for r in rows}) == 114
counts = Counter(row['batch'] for row in rows)
assert sum(p['verified_runs'] for p in plans if p['phase'] == 'formal') == 90
assert sum(p['verified_runs'] for p in plans if p['phase'] == 'diagnostic') == 24
for p in plans:
    batch = p['batch']
    assert counts[batch] == p['verified_runs']
    assert all(r['source_commit'] == p['source_commit'] for r in rows if r['batch'] == batch)
    if p['phase'] == 'diagnostic':
        raw = (root / 'plans' / f'{batch}.json').read_bytes()
        plan = json.loads(raw)
        assert sha256(raw).hexdigest() == p['original_plan_file_sha256']
        assert plan['design']['partition'] == 'development'
        encoded = json.dumps(plan['design'], sort_keys=True, separators=(',', ':'), allow_nan=False,
                             ensure_ascii=False).encode('utf-8')
        assert sha256(encoded).hexdigest() == plan['design_sha256'] == p['design_sha256']
recovery = json.loads((root / 'recovery-integrity.json').read_text())
assert recovery['completed_arms'] == {'adaptive_backfill': 6, 'elastic_reservation': 6}
assert recovery['archive_sha256'] in {a['sha256'] for a in json.loads((root / 'raw-archive-index.json').read_text())}
print('Verified 90 formal and 24 diagnostic runs, exact supplemental plans, and recovered archive index.')
