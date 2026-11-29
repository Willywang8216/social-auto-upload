"""The daily ceiling stops claiming instead of silently posting more."""
import sqlite3

from myUtils import jobs


def _conn(rows):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE publish_job_targets "
                 "(id INTEGER PRIMARY KEY, status TEXT, finished_at TEXT)")
    conn.executemany("INSERT INTO publish_job_targets(status, finished_at) VALUES (?, ?)", rows)
    return conn


def test_default_cap_is_two():
    assert jobs.DAILY_PUBLISH_CAP == 2


def test_two_successes_today_reach_the_cap():
    today = jobs._now_iso()[:10]
    conn = _conn([("succeeded", today + "T01:00:00"), ("succeeded", today + "T07:00:00")])
    assert jobs._daily_cap_reached(conn, jobs._now_iso(), cap=2) is True
    assert jobs._daily_cap_reached(conn, jobs._now_iso(), cap=3) is False


def test_yesterdays_successes_do_not_count():
    yesterday = (jobs._now_iso()[:10], )
    conn = _conn([("succeeded", "2000-01-01T01:00:00"), ("succeeded", "2000-01-01T07:00:00")])
    assert jobs._daily_cap_reached(conn, jobs._now_iso(), cap=2) is False


def test_a_zero_cap_disables_the_limit():
    conn = _conn([("succeeded", jobs._now_iso())])
    assert jobs._daily_cap_reached(conn, jobs._now_iso(), cap=0) is False
