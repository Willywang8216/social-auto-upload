"""The credential canary must alert on the transition, not on every probe."""
from __future__ import annotations

import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from myUtils import credential_health as ch


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "database.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE accounts (id INTEGER PRIMARY KEY, platform TEXT, account_name TEXT, "
        "config_json TEXT, enabled INTEGER DEFAULT 1)"
    )
    conn.execute(
        "INSERT INTO accounts (id, platform, account_name, config_json, enabled) "
        "VALUES (7, 'instagram', 'acct', '{\"expires_at\": \"2099-01-01T00:00:00Z\"}', 1)"
    )
    conn.commit()
    conn.close()
    return path


def _config(tmp_path: Path, *, client_id: str = "") -> Path:
    path = tmp_path / "rclone.conf"
    lines = ["[GDrive-test]", "type = drive"]
    if client_id:
        lines += [f"client_id = {client_id}", "client_secret = secret"]
    lines.append('token = {"access_token":"a","refresh_token":"r","expiry":"2099-01-01T00:00:00Z"}')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _result(returncode: int, stderr: str = ""):
    return subprocess.CompletedProcess(args=["rclone"], returncode=returncode,
                                       stdout="", stderr=stderr)


def test_classify_error_prefers_quota_over_forbidden():
    assert ch.classify_error("403: userRateLimitExceeded quota") == "quota"
    assert ch.classify_error("invalid_grant: maybe token expired") == "auth"
    assert ch.classify_error("didn't find section in config") == "missing"
    assert ch.classify_error("i/o timeout") == "transport"


def test_sweep_alerts_once_per_transition(tmp_path):
    db = _db(tmp_path)
    cfg = _config(tmp_path)
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    alerts: list[str] = []

    failed = ch.run_sweep(db, config_path=cfg, now=now, force=True,
                          runner=lambda cmd, timeout: _result(1, "invalid_grant: token expired"),
                          alert=lambda subject, body: alerts.append(subject))
    assert failed["checked"] == 2  # one rclone remote + one enabled account
    assert failed["transitions"][0]["to"] == "failed"
    assert len(alerts) == 1 and "Drive credential failed" in alerts[0]

    # Same broken credential a minute later: no second page.
    again = ch.run_sweep(db, config_path=cfg, now=now + timedelta(minutes=1), force=True,
                         runner=lambda cmd, timeout: _result(1, "invalid_grant"),
                         alert=lambda subject, body: alerts.append(subject))
    assert again["transitions"] == []
    assert len(alerts) == 1

    # Fixed: one recovery notice, and the row records ok.
    fixed = ch.run_sweep(db, config_path=cfg, now=now + timedelta(minutes=2), force=True,
                         runner=lambda cmd, timeout: _result(0),
                         alert=lambda subject, body: alerts.append(subject))
    assert fixed["transitions"][0]["from"] == "failed"
    assert fixed["transitions"][0]["to"] == "ok"
    assert any("recovered" in subject for subject in alerts)
    assert ch.status_rows(db)[0]["status"] == "ok"


def test_custom_client_is_unverified_not_broken(tmp_path):
    db = _db(tmp_path)
    cfg = _config(tmp_path, client_id="abc.apps.googleusercontent.com")
    alerts: list[str] = []
    result = ch.run_sweep(db, config_path=cfg, force=True,
                          runner=lambda cmd, timeout: _result(0),
                          alert=lambda subject, body: alerts.append(subject))
    assert result["transitions"][0]["to"] == "warning"
    assert "unverified" in alerts[0].lower()
    # The recurring monitor must not repeat a warning; only a failure is a finding.
    assert ch.problems(db) == []


def test_expired_account_token_is_auth_failure(tmp_path):
    row = {"config_json": '{"expires_at": "2020-01-01T00:00:00Z"}'}
    result = ch.probe_account(row, now=datetime(2026, 12, 8, tzinfo=timezone.utc))
    assert result["status"] == "failed"
    assert result["error_class"] == "auth"


def test_probe_uses_the_writable_config_copy(tmp_path, monkeypatch):
    from myUtils import rclone_config
    cfg = _config(tmp_path)
    writable = tmp_path / "writable.conf"
    writable.write_text(cfg.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(rclone_config, "writable_rclone_config", lambda *a, **k: str(writable))
    seen = {}

    def runner(command, timeout):
        seen["config"] = command[command.index("--config") + 1]
        return _result(0)

    ch.probe_drive(cfg, "GDrive-test", runner=runner)
    assert seen["config"] == str(writable)


def test_sweep_throttles_itself(tmp_path):
    db = _db(tmp_path)
    cfg = _config(tmp_path)
    first = ch.run_sweep(db, config_path=cfg, force=True,
                         runner=lambda cmd, timeout: _result(0), alert=lambda s, b: None)
    assert first["skipped"] is False
    second = ch.run_sweep(db, config_path=cfg, alert=lambda s, b: None)
    assert second["skipped"] is True