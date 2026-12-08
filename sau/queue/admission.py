"""Admission: the one gate every publication passes before it is queued.

Five questions, asked in this order, and the first one that fails is the reason
recorded:

1. ``nsfw_platform``   may this rating go to this platform at all?
2. ``language_mismatch``  does the copy speak a language the audience declares?
3. ``media_incomplete``   are the bytes hashed, i.e. is the payload identifiable?
4. ``horizon_exceeded``   is the due time inside the 14-day horizon?
5. ``copy_too_long``      does the copy fit the platform's limit?

Order matters for the operator reading the trail: a nude clip aimed at Instagram
is reported as ``nsfw_platform`` even if its copy is also too long, because the
ban is the answer. Every submission writes an ``admission`` row, accepted or
refused; a refusal inserts no publication, so nothing that failed admission can
be claimed by a worker later.

The caller owns ``content`` and ``destination`` rows and passes their ids in the
dicts; this module never inserts or edits them.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from ..core import policy
from . import db, write

NSFW_PLATFORM = "nsfw_platform"
LANGUAGE_MISMATCH = "language_mismatch"
MEDIA_INCOMPLETE = "media_incomplete"
HORIZON_EXCEEDED = "horizon_exceeded"
COPY_TOO_LONG = "copy_too_long"

#: The complete refusal vocabulary. ``None`` is recorded for an acceptance.
REASONS: tuple[str, ...] = (
    NSFW_PLATFORM,
    LANGUAGE_MISMATCH,
    MEDIA_INCOMPLETE,
    HORIZON_EXCEEDED,
    COPY_TOO_LONG,
)


def _record(
    conn: sqlite3.Connection,
    *,
    content: dict[str, Any],
    destination: dict[str, Any],
    accepted: bool,
    reason: str | None,
    detail: str | None,
    now: str,
) -> int:
    cursor = conn.execute(
        "INSERT INTO admission (content_id, destination_id, accepted, reason, detail, at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            content.get("id"),
            destination.get("id"),
            1 if accepted else 0,
            reason,
            detail,
            now,
        ),
    )
    return int(cursor.lastrowid or 0)


def refusal(
    *,
    content: dict[str, Any],
    destination: dict[str, Any],
    due_at: str,
    media_names: list[str],
    has_sha: bool,
    now: str,
) -> tuple[str, str] | None:
    """The first refusal ``(reason, detail)``, or ``None`` when admissible.

    Pure: no database, no clock of its own. ``now`` is passed in so a test can pin
    the horizon.
    """
    platform = str(destination.get("platform") or "")
    rating = policy.rating(media_names)
    if not policy.may_send(rating, platform):
        return (
            NSFW_PLATFORM,
            "rating %s may not be sent to %s" % (rating, platform or "<no platform>"),
        )
    if not policy.language_matches(
        content.get("language"), destination.get("audience_language")
    ):
        return (
            LANGUAGE_MISMATCH,
            "language %r does not match audience %r"
            % (content.get("language"), destination.get("audience_language")),
        )
    if not has_sha:
        return (MEDIA_INCOMPLETE, "media is not hashed yet, so it cannot be published")
    due = db.parse_iso(due_at)
    latest = db.parse_iso(now) + db.HORIZON
    if due > latest:
        return (
            HORIZON_EXCEEDED,
            "due_at %s is beyond the %d-day horizon (%s)"
            % (db.format_iso(due), db.HORIZON.days, db.format_iso(latest)),
        )
    message = content.get("message") or ""
    if not policy.copy_fits(platform, message):
        return (
            COPY_TOO_LONG,
            "copy is %d characters; %s allows %s"
            % (len(message), platform, policy.COPY_LIMITS.get(platform.lower())),
        )
    return None


def submit(
    conn: sqlite3.Connection,
    *,
    content: dict[str, Any],
    destination: dict[str, Any],
    due_at: str,
    media_names: list[str],
    has_sha: bool,
    now: str | None = None,
) -> tuple[int | None, int]:
    """Admit one publication and return ``(publication_id, admission_id)``.

    On refusal the admission row is the whole result: ``publication_id`` is
    ``None`` and no publication exists. On acceptance the publication is inserted
    in ``admitted`` and moved through :func:`sau.queue.write.schedule`, so it
    reaches ``scheduled`` by the same fenced path as everything else and the
    horizon guard is enforced twice rather than bypassed by a direct insert.
    """
    current = now or db.now_iso()
    with db.transaction(conn):
        refused = refusal(
            content=content,
            destination=destination,
            due_at=due_at,
            media_names=media_names,
            has_sha=has_sha,
            now=current,
        )
        if refused is not None:
            reason, detail = refused
            if reason not in REASONS:  # pragma: no cover - fence against a new code
                raise AssertionError("unregistered refusal reason %r" % (reason,))
            admission_id = _record(
                conn,
                content=content,
                destination=destination,
                accepted=False,
                reason=reason,
                detail=detail,
                now=current,
            )
            return None, admission_id

        admission_id = _record(
            conn,
            content=content,
            destination=destination,
            accepted=True,
            reason=None,
            detail=None,
            now=current,
        )
        cursor = conn.execute(
            "INSERT INTO publication"
            " (content_id, destination_id, state, due_at, created_at, updated_at)"
            " VALUES (?, ?, 'admitted', ?, ?, ?)",
            (
                content.get("id"),
                destination.get("id"),
                db.format_iso(db.parse_iso(due_at)),
                current,
                current,
            ),
        )
        publication_id = int(cursor.lastrowid or 0)
        write.schedule(conn, publication_id, due_at, now=current)
    return publication_id, admission_id
