"""MCP tools for the social inbox.

The read tools are cheap and safe.  The two write tools require ``approved_by``
as an explicit argument, so an agent cannot approve its own message by
omission, and both go through :func:`myUtils.social.approval.send` — the same
state machine, window check and daily cap the HTTP API uses.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP


def _connect():
    from myUtils.social import store

    conn = store.connect()
    store.ensure_schema(conn)
    return conn


def register(mcp: FastMCP) -> None:
    from myUtils.social import approval, audit, store
    from myUtils.social.adapters import registered
    from myUtils.social.capabilities import dm_platforms, platform_matrix, reply_platforms

    @mcp.tool(
        name="social_capabilities",
        description=(
            "What each publishing platform can do from Socialupload: publish, reply, DM, "
            "the customer-service window, and whether an adapter exists. Dcard and Threads "
            "report dm=false with the reason."
        ),
    )
    def social_capabilities() -> dict[str, Any]:
        return {
            "platforms": platform_matrix(),
            "reply_platforms": reply_platforms(),
            "dm_platforms": dm_platforms(),
            "adapters": registered(),
        }

    @mcp.tool(
        name="social_accounts",
        description="Accounts joined to their brand profile, with the reply/DM ability of each platform. No credentials.",
    )
    def social_accounts(profile_id: int | None = None) -> dict[str, Any]:
        conn = _connect()
        try:
            return {"accounts": store.list_accounts(conn, profile_id=profile_id)}
        finally:
            conn.close()

    @mcp.tool(
        name="social_inbox",
        description="Open conversation threads, newest first, with the messaging window state where one applies.",
    )
    def social_inbox(profile_id: int | None = None, platform: str | None = None, limit: int = 50) -> dict[str, Any]:
        from myUtils.social.capabilities import capability_for

        conn = _connect()
        try:
            threads = store.list_inbox(conn, profile_id=profile_id, platform=platform, limit=limit)
            for thread in threads:
                capability = capability_for(thread.get("platform"))
                if capability.dm and capability.dm_window_hours:
                    thread["window"] = store.window_state(
                        conn, int(thread["id"]), hours=capability.dm_window_hours
                    )
            return {"threads": threads}
        finally:
            conn.close()

    @mcp.tool(
        name="social_draft",
        description="Write a reply or DM draft against a thread. Nothing is sent; a human approves it afterwards.",
    )
    def social_draft(
        thread_id: int,
        body: str,
        kind: str = "reply",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        from myUtils.social.capabilities import capability_for

        body = str(body or "").strip()
        kind = str(kind or "").strip()
        if kind not in {"reply", "dm"}:
            return {"ok": False, "error": "kind must be 'reply' or 'dm'"}
        if not body:
            return {"ok": False, "error": "body is required"}
        conn = _connect()
        try:
            thread = store.get_thread(conn, int(thread_id))
            if thread is None:
                return {"ok": False, "error": f"unknown thread {thread_id}"}
            capability = capability_for(thread["platform"])
            if kind == "dm" and not capability.dm:
                return {"ok": False, "code": "UNSUPPORTED", "error": capability.note}
            if kind == "reply" and not capability.reply:
                return {"ok": False, "code": "UNSUPPORTED", "error": capability.note}
            key = idempotency_key or f"{thread_id}:{kind}:{store.sha256_text(body)[:32]}"
            draft = store.create_draft(
                conn,
                thread_id=int(thread_id),
                kind=kind,
                platform=capability.platform,
                body=body,
                idempotency_key=key,
            )
            return {"ok": True, "draft": draft}
        except Exception as exc:  # noqa: BLE001
            from myUtils.social.base import SocialError
            if isinstance(exc, SocialError):
                return {"ok": False, **exc.to_dict()}
            return {"ok": False, "error": str(exc)[:300]}
        finally:
            conn.close()

    @mcp.tool(
        name="social_reply",
        description="Send an approved reply. approved_by must name the human who approved it.",
    )
    def social_reply(draft_id: int, approved_by: str) -> dict[str, Any]:
        return _send(draft_id, approved_by, "reply")

    @mcp.tool(
        name="social_dm",
        description=(
            "Send an approved direct message. Refuses with NEEDS_HUMAN_AGENT once the messaging "
            "window has closed, and UNSUPPORTED on platforms with no DM API."
        ),
    )
    def social_dm(draft_id: int, approved_by: str) -> dict[str, Any]:
        return _send(draft_id, approved_by, "dm")

    @mcp.tool(name="social_audit", description="Recent send attempts: outcome, refusal code, length and hash. No message bodies.")
    def social_audit(limit: int = 100) -> dict[str, Any]:
        return {"events": audit.read_events(limit)}

    def _send(draft_id: int, approved_by: str, kind: str) -> dict[str, Any]:
        from myUtils.social.base import SocialError

        conn = _connect()
        try:
            draft = store.get_draft(conn, int(draft_id))
            if draft is None:
                return {"ok": False, "error": f"unknown draft {draft_id}"}
            if draft["kind"] != kind:
                return {"ok": False, "error": f"draft {draft_id} is a {draft['kind']}, not a {kind}"}
            return approval.send(conn, int(draft_id), approved_by=approved_by, expected_kind=kind)
        except SocialError as exc:
            return {"ok": False, **exc.to_dict()}
        finally:
            conn.close()