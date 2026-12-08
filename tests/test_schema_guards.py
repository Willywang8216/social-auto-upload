"""The database must refuse what the state machine refuses."""
import sqlite3
import tempfile
from pathlib import Path

SCHEMA = Path(__file__).resolve().parents[1] / "sau" / "queue" / "schema.sql"


def _fresh():
    path = Path(tempfile.mkdtemp()) / "guards.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    conn.execute("insert into account(platform,name) values('telegram','t')")
    conn.execute("insert into account(platform,name) values('instagram','i')")
    conn.execute("insert into content(id,language,rating,message,created_at) values(1,'zh-Hant','sfw','m','now')")
    conn.execute("insert into content(id,language,rating,message,created_at) values(2,'zh-Hant','nsfw','m','now')")
    conn.execute("insert into destination(id,platform,account_id) values(1,'telegram',1)")
    conn.execute("insert into destination(id,platform,account_id) values(2,'instagram',2)")
    return conn


def _refused(conn, sql, args=()):
    try:
        conn.execute(sql, args)
    except sqlite3.DatabaseError:
        return True
    return False


def test_a_publication_cannot_be_inserted_already_finished():
    conn = _fresh()
    sql = ("insert into publication(id,content_id,destination_id,state,due_at,created_at,updated_at)"
           " values(1,1,1,'delivered','2026-12-09','now','now')")
    assert _refused(conn, sql) is True


def test_nsfw_cannot_be_claimed_for_a_restricted_platform():
    conn = _fresh()
    conn.execute("insert into publication(id,content_id,destination_id,state,due_at,created_at,updated_at)"
                 " values(2,2,2,'scheduled','2026-12-09','now','now')")
    assert _refused(conn, "update publication set state='claimed' where id=2") is True


def test_sfw_can_be_claimed_for_a_restricted_platform():
    conn = _fresh()
    conn.execute("insert into publication(id,content_id,destination_id,state,due_at,created_at,updated_at)"
                 " values(3,1,2,'scheduled','2026-12-09','now','now')")
    conn.execute("update publication set state='claimed' where id=3")


def test_a_failure_kind_must_be_known():
    conn = _fresh()
    conn.execute("insert into publication(id,content_id,destination_id,state,due_at,created_at,updated_at)"
                 " values(4,1,1,'claimed','2026-12-09','now','now')")
    assert _refused(conn, "update publication set failure_kind='banana' where id=4") is True


def test_a_sha256_must_be_lowercase_hex():
    conn = _fresh()
    bad = "insert into media_object(sha256,size_bytes,mime,storage_key,created_at)" \
          " values('ZZZ','1','video/mp4','k','now')"
    assert _refused(conn, bad) is True


def test_a_credential_may_be_inserted_without_a_status():
    conn = _fresh()
    conn.execute("insert into credential(provider,principal) values('google','x')")
    assert conn.execute("select status from credential").fetchone()[0] == "unknown"


def test_only_one_open_incident_per_scope_and_kind():
    conn = _fresh()
    conn.execute("insert into incident(scope,kind,opened_at) values('drive','auth','now')")
    dup = "insert into incident(scope,kind,opened_at) values('drive','auth','now')"
    assert _refused(conn, dup) is True
    conn.execute("update incident set closed_at='now' where scope='drive'")
    conn.execute(dup)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("schema guard tests ok")
