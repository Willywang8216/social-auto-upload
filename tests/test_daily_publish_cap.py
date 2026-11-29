"""Each account gets its own two contents a day; destinations do not count."""
import sqlite3

from myUtils import jobs


def _conn(rows):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE publish_job_targets "
                 "(id INTEGER PRIMARY KEY, status TEXT, finished_at TEXT, "
                 " account_ref TEXT, file_ref TEXT, job_id INTEGER)")
    conn.executemany("INSERT INTO publish_job_targets"
                     "(status, finished_at, account_ref, file_ref, job_id) "
                     "VALUES (?, ?, ?, ?, ?)", rows)
    return conn


def _today():
    return jobs._now_iso()[:10] + "T01:00:00"


def test_one_content_across_eight_accounts_is_one_each():
    today = _today()
    rows = [("succeeded", today, "account:%d" % n, "campaign_post:1", n) for n in range(8)]
    conn = _conn(rows)
    buckets = jobs._account_content_keys(conn, jobs._now_iso())
    assert len(buckets) == 8
    assert all(len(keys) == 1 for keys in buckets.values())
    assert jobs._account_cap_reached(conn, "account:0", jobs._now_iso(), cap=2) is False


def test_one_account_two_contents_reaches_its_cap_only():
    today = _today()
    rows = [("succeeded", today, "account:133", "campaign_post:1", 1),
            ("succeeded", today, "account:133", "campaign_post:2", 2),
            ("succeeded", today, "account:112", "campaign_post:3", 3)]
    conn = _conn(rows)
    assert jobs._account_cap_reached(conn, "account:133", jobs._now_iso(), cap=2) is True
    assert jobs._account_cap_reached(conn, "account:112", jobs._now_iso(), cap=2) is False


def test_an_accounts_in_flight_content_counts():
    conn = _conn([("awaiting_delivery", None, "account:133", "campaign_post:9", 9)])
    assert jobs._account_content_keys(conn, jobs._now_iso())["account:133"] == {"campaign_post:9"}


def test_yesterdays_content_does_not_count():
    conn = _conn([("succeeded", "2000-01-01T01:00:00", "account:133", "campaign_post:1", 1)])
    assert jobs._account_content_keys(conn, jobs._now_iso()) == {}
    assert jobs._daily_cap_reached(conn, jobs._now_iso(), cap=2) is False


def test_a_zero_cap_disables_the_limit():
    conn = _conn([("succeeded", _today(), "account:133", "campaign_post:1", 1)])
    assert jobs._account_cap_reached(conn, "account:133", jobs._now_iso(), cap=0) is False
