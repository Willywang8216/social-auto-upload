"""Keep lifecycle mutations in jobs and reconciliation in queue_doctor.

Grandfather existing offline maintenance scripts, but do not let their SQL
surface grow. This is a source budget, not a substitute for transaction tests.
"""
from collections import Counter
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
BUDGET = {
    'myUtils/queue_doctor.py': 2,
    'scripts/audit_language_routing.py': 1,
    'scripts/backfill_audio_language.py': 1,
    'scripts/compact_queue.py': 1,
    'scripts/optimize_schedule.py': 1,
    'scripts/purge_permanent_failures.py': 2,
    'scripts/purge_unrecoverable_targets.py': 1,
    'scripts/recheck_cancelled_language.py': 1,
    'scripts/reconcile_publish_state.py': 1,
    'scripts/reprep_campaigns.py': 1,
    'scripts/respace_pending_targets.py': 1,
}


def test_direct_target_update_budget():
    updates = re.compile(r'\bUPDATE\s+(?:OR\s+\w+\s+)?["`\[]?publish_job_targets\b', re.I)
    found = Counter()
    paths = list(ROOT.glob('*.py'))
    for directory in ['myUtils', 'scripts', 'sau_app', 'sau_inbox', 'mcp_server', 'uploader', 'sau_core']:
        paths.extend((ROOT / directory).rglob('*.py'))
    for path in paths:
        name = path.relative_to(ROOT).as_posix()
        if name != 'myUtils/jobs.py':
            found[name] = len(updates.findall(path.read_text(encoding='utf-8')))
    excess = found - Counter(BUDGET)
    assert not excess, f'Route new target writes through myUtils.jobs: {excess}'
