"""Notion REST accessor for the SAU long-form scheduler.

Talks to the Notion API directly (version 2022-06-28) with an integration
token, so the pipeline does not depend on the MCP transport.

Two operations are needed:

* ``fetch_pending_rows(db_id)`` — pages whose publish column == 完成未發布
* ``mark_published(page_id)`` — set that column to 完成已發布

The publish column's *type* (select / status / rich_text) is discovered per
database, so the accessor keeps working if the operator changes it.

Token resolution order:
1. explicit ``token=`` argument
2. ``NOTION_TOKEN`` env var
3. ``NOTION_TOKEN_FILE`` env var (a file containing the token, or the
   ``{"access_token": ...}`` JSON the self-hosted bridge writes)
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from urllib.parse import quote
from pathlib import Path

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"

# Must match the Notion option names exactly. Both databases use 發佈, not
# 發布; the old spelling made every query fail with a 400 validation_error.
FINISHED_UNPUBLISHED = "完成未發佈"
FINISHED_PUBLISHED = "完成已發佈"

_PUBLISH_PROPERTY_CANDIDATES = ("publish", "Publish", "發布", "狀態", "Status")


class NotionError(RuntimeError):
    """Any Notion API failure, carrying the API's own message."""


def _read_token(explicit: str | None = None) -> str:
    if explicit:
        return explicit.strip()
    env = os.environ.get("NOTION_TOKEN", "").strip()
    if env:
        return env
    path = os.environ.get("NOTION_TOKEN_FILE", "").strip()
    if path:
        raw = Path(path).read_text(encoding="utf-8").strip()
        if raw.startswith("{"):
            data = json.loads(raw)
            return str(data.get("access_token") or data.get("accessToken") or "").strip()
        return raw
    return ""


class NotionAccessor:
    """Thin Notion API client: query a database, patch a page property."""

    def __init__(self, token: str | None = None, *, timeout: int = 20):
        self._token = _read_token(token)
        self._timeout = timeout

    # ---- transport ---------------------------------------------------
    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        if not self._token:
            raise NotionError(
                "No Notion token: pass token=, set NOTION_TOKEN, or NOTION_TOKEN_FILE")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{NOTION_API}{path}", data=data, method=method,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Notion-Version": NOTION_VERSION,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                return json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            raise NotionError(f"Notion API {exc.code} on {method} {path}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise NotionError(f"Notion API unreachable: {exc}") from exc

    # ---- schema ------------------------------------------------------
    def publish_property(self, db_id: str, *, name: str | None = None) -> tuple[str, str]:
        """Return (property_name, type) for the database's publish column.

        ``name`` overrides the guesswork. The Teaching database marks
        publication in 網站狀態 rather than the 狀態 column the candidate list
        finds first, and there is no option spelled 完成未發佈 to fall back on.
        """
        db = self._request("GET", f"/databases/{db_id}")
        props = db.get("properties") or {}
        if name:
            spec = props.get(name)
            if spec is None:
                raise NotionError(
                    f"property {name!r} not found in database {db_id}; "
                    f"properties: {sorted(props)}")
            return name, str(spec.get("type") or "")
        for name in _PUBLISH_PROPERTY_CANDIDATES:
            if name in props:
                return name, str(props[name].get("type") or "")
        # Fall back to any property that carries the 完成未發布 option.
        for name, spec in props.items():
            ptype = str(spec.get("type") or "")
            options = (spec.get(ptype) or {}).get("options") if ptype else None
            for option in options or []:
                if str(option.get("name")) == FINISHED_UNPUBLISHED:
                    return name, ptype
        raise NotionError(
            f"No publish column found in database {db_id}; "
            f"properties: {sorted(props)}")

    # ---- rows --------------------------------------------------------
    def fetch_pending_rows(self, db_id: str, *, status: str = FINISHED_UNPUBLISHED,
                           property_name: str | None = None) -> list[dict]:
        """Pages whose publish column equals ``status``.

        The name is historical: the scheduler asks for 完成未發佈 (ready to go).
        A *history* consumer such as the RAG index asks for 完成已發佈 (already
        published) instead - and reusing the scheduler's query unchanged is the
        difference between indexing every past piece and indexing nothing at
        all, which is exactly what the index CLI did until this parameter
        existed.
        """
        # Only pass the override when there is one: callers and tests that stub
        # publish_property keep working unchanged for the default path.
        if property_name:
            name, ptype = self.publish_property(db_id, name=property_name)
        else:
            name, ptype = self.publish_property(db_id)
        condition = {
            "property": name,
            "select": {"equals": status},
        }
        if ptype == "status":
            condition = {"property": name, "status": {"equals": status}}
        elif ptype == "rich_text":
            condition = {"property": name, "rich_text": {"equals": status}}

        rows: list[dict] = []
        cursor: str | None = None
        while True:
            body: dict = {"filter": condition, "page_size": 50}
            if cursor:
                body["start_cursor"] = cursor
            page = self._request("POST", f"/databases/{db_id}/query", body)
            for result in page.get("results", []):
                properties = result.get("properties") or {}
                rows.append({
                    "page_id": result.get("id"),
                    "title": _extract_title(properties),
                    "content": _extract_body(properties),
                    "publish_status": status,
                    "url": result.get("url"),
                    **_extract_fields(properties),
                })
            if not page.get("has_more"):
                break
            cursor = page.get("next_cursor")
        return rows

    def mark_published(self, page_id: str, db_id: str | None = None) -> dict:
        """Set the publish column to 完成已發布."""
        if db_id is None:
            page = self._request("GET", f"/pages/{page_id}")
            parent = page.get("parent") or {}
            db_id = parent.get("database_id")
            if not db_id:
                raise NotionError(f"page {page_id} has no database parent")
        name, ptype = self.publish_property(db_id)
        if ptype == "status":
            value = {"status": {"name": FINISHED_PUBLISHED}}
        elif ptype == "rich_text":
            value = {"rich_text": [{"text": {"content": FINISHED_PUBLISHED}}]}
        else:
            value = {"select": {"name": FINISHED_PUBLISHED}}
        return self._request("PATCH", f"/pages/{page_id}", {"properties": {name: value}})

    # ---- page body ---------------------------------------------------
    def fetch_page_text(self, page_id: str, *, max_blocks: int = 2000) -> str:
        """Concatenated plain text of a page's blocks.

        The operator's long-form lives in the page body, not in a rich_text
        property. Reading only the property is why the index CLI reported
        "3 publishable rows but all have an empty content property" against a
        database full of published articles: the rows were fine, the reader
        was looking in the wrong place.
        """
        text_block_types = {
            "paragraph", "heading_1", "heading_2", "heading_3",
            "bulleted_list_item", "numbered_list_item", "quote", "code",
        }
        lines: list[str] = []
        cursor: str | None = None
        seen = 0
        while True:
            path = f"/blocks/{page_id}/children?page_size=100"
            if cursor:
                path = f"{path}&start_cursor={quote(str(cursor), safe='')}"
            payload = self._request("GET", path)
            for block in payload.get("results") or []:
                seen += 1
                if seen > max_blocks:
                    return "\n\n".join(lines).strip()
                kind = str(block.get("type") or "")
                if kind in text_block_types:
                    text = _plain(block.get(kind) or {}, "rich_text")
                    if text.strip():
                        lines.append(text.strip())
            if not payload.get("has_more"):
                break
            cursor = payload.get("next_cursor")
        return "\n\n".join(lines).strip()


def _extract_title(properties: dict) -> str:
    for spec in properties.values():
        if spec.get("type") == "title":
            return "".join(part.get("plain_text", "") for part in spec.get("title") or [])
    return ""


def _extract_body(properties: dict) -> str:
    """Best-effort long-form body: the first rich_text property that is not the
    publish column, else the page's title (page content is fetched separately
    by the CLI when needed)."""
    for name, spec in properties.items():
        if spec.get("type") == "rich_text" and name.lower() not in ("publish", "發布", "狀態"):
            text = "".join(part.get("plain_text", "") for part in spec.get("rich_text") or [])
            if text.strip():
                return text
    return ""


#: ``Types`` values that hold operator scaffolding, never reader-facing
#: content: prompt libraries and Notion site configuration.
SKIP_TYPES = frozenset({"prompts", "site settings"})


def _plain(spec: dict, key: str) -> str:
    return "".join(part.get("plain_text", "") for part in spec.get(key) or [])


def _select_name(spec: dict) -> str:
    name = spec.get(spec.get("type") or "select")
    if isinstance(name, dict):
        return str(name.get("name") or "")
    return ""


def _file_url(spec: dict) -> str:
    """First usable URL of a Notion ``files`` property.

    Hosted uploads carry ``file.url`` and external links carry ``external.url``;
    Notion expires the former, so it is fetched at read time rather than cached.
    """

    for item in spec.get("files") or []:
        if not isinstance(item, dict):
            continue
        for key in ("file", "external"):
            url = (item.get(key) or {}).get("url")
            if isinstance(url, str) and url.strip():
                return url.strip()
    return ""


def _extract_fields(properties: dict) -> dict:
    """Everything the scheduler needs beyond title and body.

    ``Film order`` is the series position the operator already maintains and
    ``Featureimg`` is the thumbnail Notion already stores. Neither was read, so
    episodes could be scheduled out of order and a video never inherited the
    thumbnail the operator picked for it.
    """

    order = (properties.get("Film order") or {}).get("number")
    return {
        "film_order": int(order) if isinstance(order, (int, float)) and not isinstance(order, bool) else None,
        "featureimg": _file_url(properties.get("Featureimg") or {}),
        "types": _select_name(properties.get("Types") or {}),
        "category": _select_name(properties.get("Category") or {}),
        "keyword": _plain(properties.get("keyword") or {}, "rich_text"),
        "meta": _plain(properties.get("meta") or {}, "rich_text"),
    }


def is_publishable(row: dict) -> bool:
    """False for rows the scheduler must never publish (prompts, site settings)."""

    return str(row.get("types") or "").strip().lower() not in SKIP_TYPES
