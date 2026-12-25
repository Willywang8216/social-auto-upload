"""Append-only audit trail for anything the social inbox sends.

One JSON object per line, so a grep over a month is still cheap, and the body of
a message is never written in full: the hash proves which text went out, and the
first 80 redacted characters are enough for a human to recognise it.  Writing an
audit line must never break a send, so failures here are swallowed after being
reported to the caller's return value.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from myUtils.social.store import sha256_text

__all__ = ["audit_path", "read_events", "summarise", "write_event"]

_PREVIEW = 80


def audit_path() -> Path:
    override = os.environ.get("SAU_SOCIAL_AUDIT_PATH")
    if override:
        return Path(override)
    root = os.environ.get("SAU_SOCIAL_AUDIT_DIR")
    base = Path(root) if root else Path(__file__).resolve().parents[2] / "logs" / "social"
    return base / "audit.jsonl"


def _redact(text: str) -> str:
    try:
        from myUtils.secret_redaction import redact_text

        return str(redact_text(text))
    except Exception:  # pragma: no cover - redaction is best effort
        return str(text)


def summarise(
    *,
    action: str,
    platform: str,
    kind: str,
    outcome: str,
    code: str | None = None,
    text: str | None = None,
    draft_id: int | None = None,
    account_id: int | None = None,
    detail: dict[str, Any] | None = None,
) -> dict:
    """Build one audit record without ever holding the full body."""

    body = str(text or "")
    return {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "action": action,
        "platform": platform,
        "kind": kind,
        "outcome": outcome,
        "code": code,
        "draft_id": draft_id,
        "account_id": account_id,
        "length": len(body),
        "sha256": sha256_text(body) if body else None,
        "preview": _redact(body[:_PREVIEW]) if body else None,
        "detail": detail or {},
    }


def write_event(event: dict) -> bool:
    """Append one redacted record.  Returns False when it could not be written."""

    try:
        path = audit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            key: (_redact(value) if key == "preview" and value else value)
            for key, value in event.items()
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        return True
    except Exception:  # pragma: no cover - never break a send over a log line
        return False


def read_events(limit: int = 100) -> list[dict]:
    """The most recent audit records, newest last."""

    path = audit_path()
    if not path.exists():
        return []
    wanted = max(1, min(int(limit), 1000))
    lines: list[str] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                lines.append(line)
                if len(lines) > wanted * 4:
                    lines = lines[-wanted:]
    events: list[dict] = []
    for line in lines[-wanted:]:
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events
