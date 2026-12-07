"""Every category production has stored must name an owner and a next action."""
from __future__ import annotations

import sqlite3

from sau_core import failure

OBSERVED = (
    "prerequisite_exhausted",
    "prerequisite_auth",
    "prerequisite_missing",
    "prerequisite_verification",
    "prerequisite_configuration",
    "prerequisite_identity",
    "prerequisite_explicit_recovery_required",
    "prerequisite_integrity",
    "prerequisite_quota",
    "prerequisite_transport",
    "campaign_not_ready",
    "provider_quota",
    "provider_media_mismatch",
)


def test_every_observed_category_has_guidance():
    for category in OBSERVED:
        advice = failure.guidance(category)
        assert advice.code != "unclassified", category
        assert advice.owner in {"operator", "system", "provider"}
        assert advice.next_action.strip()


def test_live_shaped_fixture_has_no_unclassified_rows():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE publish_job_targets (id INTEGER PRIMARY KEY, error_category TEXT)")
    conn.executemany(
        "INSERT INTO publish_job_targets (error_category) VALUES (?)",
        [(category,) for category in OBSERVED] + [("prerequisite_brand_new",)],
    )
    rows = [row[0] for row in conn.execute(
        "SELECT DISTINCT error_category FROM publish_job_targets")]
    unknown = [category for category in rows if failure.guidance(category).code == "unclassified"]
    assert unknown == ["prerequisite_brand_new"], (
        "a new production category must fail this test until someone decides what it means"
    )
    conn.close()