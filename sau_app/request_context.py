"""Per-request context that does not belong to any one route group.

These two helpers were the only truly self-contained pieces of the monolith's
request layer: both depend on Flask alone, not on the database lifecycle or on
account serialisation. Extracting them means a blueprint can ask "which
workspace is this?" and "what was the JSON body?" without importing
``sau_backend``.

The rest of the context is deliberately still in the monolith. ``_current_db_path``
looks like a one-liner but resolves through ``_ensure_legacy_db_ready`` ->
``_get_legacy_db_path`` / ``_legacy_db_missing_required_tables`` ->
``_db_connection`` and ``LEGACY_DB_REQUIRED_TABLES``; that cluster has to move as
one piece before account routes can leave (see
``docs/architecture/s6-blueprint-plan.md``).
"""
from __future__ import annotations

from flask import current_app, g, request

__all__ = ["workspace_scope", "read_json_body"]


def workspace_scope() -> str | None:
    """Workspace id to scope tenant queries by, or ``None`` for no scoping.

    ``None`` in the default ``single``/``shadow`` tenancy modes and for
    legacy-token callers. In ``enforced`` mode a Google-session caller is scoped
    to their active workspace, so cross-workspace resources resolve as 404.
    """
    config = current_app.config.get("SAU_APP_CONFIG")
    if config is None or getattr(config, "tenancy_mode", "single") != "enforced":
        return None
    ctx = getattr(g, "auth_ctx", None)
    if ctx is None or getattr(ctx, "auth_method", None) != "google_session":
        return None
    return getattr(ctx, "workspace_id", None)


def read_json_body() -> dict:
    """The request body, which must be a JSON object."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data
