"""The daily ceiling counts contents: one video to many platforms is one post."""
import sqlite3

from myUtils import jobs


def _conn(rows):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE publish_job_targets "
                 "(id INTEGER PRIMARY KEY, status TEXT, finished_at TEXT, "
                 " file_ref TEXT, job_id INTEGER)")
    conn.executemany("INSERT INTO publish_job_targets"
                     "(status, finished_at, file_ref, job_id) VALUES (?, ?, ?, ?)", rows)
    return conn


def _today():
    return jobs._now_iso()[:10] + "T01:00:00"


def test_a_content_fanned_out_to_many_targets_counts_once():
    today = _today()
    rows = [("succeeded", today, "campaign_post:1", n) for n in range(16)]
    conn = _conn(rows)
    assert len(jobs._daily_content_keys(conn, jobs._now_iso())) == 1
    assert jobs._daily_cap_reached(conn, jobs._now_iso(), cap=2) is False


def test_two_contents_reach_the_cap():
    today = _today()
    rows = [("succeeded", today, "campaign_post:1", 1),
            ("succeeded", today, "campaign_post:1", 2),
            ("succeeded", today, "campaign_post:2", 3)]
    conn = _conn(rows)
    assert len(jobs._daily_content_keys(conn, jobs._now_iso())) == 2
    assert jobs._daily_cap_reached(conn, jobs._now_iso(), cap=2) is True


def test_an_in_flight_content_still_counts():
    conn = _conn([("awaiting_delivery", None, "campaign_post:9", 9)])
    assert jobs._daily_content_keys(conn, jobs._now_iso()) == {"campaign_post:9"}


def test_yesterdays_content_does_not_count():
    conn = _conn([("succeeded", "2000-01-01T01:00:00", "campaign_post:1", 1)])
    assert jobs._daily_content_keys(conn, jobs._now_iso()) == set()
    assert jobs._daily_cap_reached(conn, jobs._now_iso(), cap=2) is False


def test_a_zero_cap_disables_the_limit():
    conn = _conn([("succeeded", "2000-01-01T01:00:00", "campaign_post:1", 1)])
    assert jobs._daily_cap_reached(conn, jobs._now_iso(), cap=0) is False
