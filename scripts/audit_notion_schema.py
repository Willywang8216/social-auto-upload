#!/usr/bin/env python3
"""Audit the NW/SW Notion databases against the schema the pipeline requires.

Why
---
``tools/notion/accessors.py`` reads properties by hard-coded name (``Film
order``, ``Featureimg``, ``Types``, ``Category``, ``keyword``, ``meta``) and the
scheduler matches publish-option strings exactly (``完成未發佈`` / ``完成已發佈``).
A rename in Notion is therefore a silent outage: the property disappears from
the row dict and the guard, the thumbnail bridge or the query filter stops
working without an error. The rows that fan out to several social platforms
need more than the current schema carries (language, rating, per-language
titles and copy, series identity, media, target platforms), so this script
compares what exists today against what the fan-out needs and exits non-zero
until the gap is closed.

Read-only
---------
Every call is ``GET /v1/databases/{id}``. ``--rows`` additionally issues
``POST /v1/databases/{id}/query``, which *queries* (reads) rows - it does not
create, update or delete anything. Nothing here ever PATCHes or POSTs content.
The integration token is read through ``tools.notion.accessors`` (env
``NOTION_TOKEN`` / ``NOTION_TOKEN_FILE``, or the repo ``.env`` that importing
``myUtils`` loads) and is never printed: error text is redacted before output.

Usage
-----
    python scripts/audit_notion_schema.py                 # both databases
    python scripts/audit_notion_schema.py --db nw         # one database
    python scripts/audit_notion_schema.py --rows          # + row-level findings
    python scripts/audit_notion_schema.py --from-json schema-snapshot.json
    python scripts/audit_notion_schema.py --quiet         # only the summary

Exit codes
----------
``0`` every required property exists with the expected type and options,
``2`` at least one required property/option is missing or mistyped,
``1`` any failure (no token, network, unknown database, unreadable snapshot).

Advisory findings (``WARN``) never change the exit code: ``Public URL`` is a
derived formula the API may refuse to create, ``Tags``/``Manual platforms``/
``NSFW blurb``/``Platform overrides`` only apply to a subset of rows.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


def _repo_root() -> Path:
    """The checkout that holds ``myUtils`` and ``tools/notion``.

    ``scripts/`` lives inside the repo, so the parent of the script directory is
    the normal answer. ``SAU_REPO_ROOT`` (and the working directory) exist so the
    audit can be run from a staged copy without installing it.
    """

    override = os.environ.get("SAU_REPO_ROOT", "").strip()
    candidates = [Path(override)] if override else []
    candidates.append(Path(__file__).resolve().parent.parent)
    candidates.append(Path.cwd())
    for candidate in candidates:
        if (candidate / "myUtils" / "__init__.py").is_file():
            return candidate
    return candidates[-1]


REPO_ROOT = _repo_root()
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Importing the package runs myUtils.env_loader.load_repo_env(), which is what
# makes NOTION_TOKEN available when the shell has not exported it.
_IMPORT_ERROR: str | None = None
try:
    import myUtils  # noqa: F401,E402  (side effect: loads the repo .env)
    from myUtils import notion_posting  # noqa: E402
    from tools.notion import accessors  # noqa: E402
except Exception as exc:  # noqa: BLE001 - reported as exit 1, never a traceback
    _IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

#: Notion tokens and gateway keys, regardless of what an exception carries.
_SECRET = re.compile(r"(?:secret_|ntn_|sk-)[A-Za-z0-9_\-]{10,}")

#: Mirrors ``myUtils.profiles.SUPPORTED_PLATFORMS``. Duplicated on purpose: this
#: script must run without importing the profile registry (which talks to the
#: publish database), and a drift here is caught by the option check below.
PIPELINE_PLATFORMS = (
    "douyin", "kuaishou", "xiaohongshu", "tencent", "bilibili", "tiktok",
    "baijiahao", "medium", "substack", "twitter", "facebook", "instagram",
    "reddit", "telegram", "youtube", "threads", "discord", "patreon",
    "teaching_blog", "nw_sw_blog", "bluesky",
)

#: The only platform wired to these two databases today
#: (``myUtils.notion_posting.BLOG_PLATFORM``); it must be selectable.
_BLOG_PLATFORM = "nw_sw_blog"
if _IMPORT_ERROR is None:
    _BLOG_PLATFORM = str(getattr(notion_posting, "BLOG_PLATFORM", _BLOG_PLATFORM))
REQUIRED_PLATFORM_OPTIONS = (_BLOG_PLATFORM,)


@dataclass(frozen=True)
class Requirement:
    """One property the pipeline needs, with the types that satisfy it."""

    name: str
    types: tuple[str, ...]
    options: tuple[str, ...] = ()
    required: bool = True
    options_ci: bool = False
    note: str = ""


@dataclass
class Finding:
    name: str
    expected: str
    actual: str
    status: str  # ok | gap | warn
    detail: str = ""


@dataclass
class DatabaseReport:
    key: str
    title: str
    db_id: str
    findings: list[Finding] = field(default_factory=list)
    row_findings: list[Finding] = field(default_factory=list)

    @property
    def gaps(self) -> list[Finding]:
        return [f for f in self.findings + self.row_findings if f.status == "gap"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings + self.row_findings if f.status == "warn"]


# ---------------------------------------------------------------------------
# what the pipeline needs
# ---------------------------------------------------------------------------
def requirements() -> tuple[Requirement, ...]:
    """The schema contract, derived from the code that reads it."""

    return (
        # -- existing, load-bearing: tools/notion/accessors.py
        Requirement(
            "publish", ("status", "select", "rich_text"),
            (accessors.FINISHED_UNPUBLISHED, accessors.FINISHED_PUBLISHED),
            note="publish column discovered by NotionAccessor.publish_property()",
        ),
        Requirement("Name", ("title",),
                    note="the only title property; _extract_title reads it"),
        Requirement("Types", ("select", "status"),
                    tuple(sorted(accessors.SKIP_TYPES)),
                    options_ci=True,
                    note="SKIP_TYPES matches these lowercased; renaming one "
                         "un-skips scaffolding rows"),
        Requirement("Category", ("select", "status"),
                    note="_select_name reads select/status only, not multi_select"),
        Requirement("Film order", ("number",),
                    note="episode guard; fractions (1.1, 7.2) are in live use"),
        Requirement("Featureimg", ("files",),
                    note="ensure_thumbnail() downloads this URL at read time"),
        # -- new: row identity and language
        Requirement("Slug", ("rich_text",),
                    note="stable public path; frontmatter slug/translationKey"),
        Requirement("Public URL", ("formula", "url"), required=False,
                    note="derived from Slug + site domain, never stored by hand"),
        Requirement("Locales", ("multi_select",), ("en", "zh"),
                    note="draft.locales; replaces guessing language from the title"),
        Requirement("Rating", ("select",), ("SFW", "NSFW"),
                    note="drives the NSFW fan-out; frontmatter audience today"),
        # -- new: per-language title and copy
        Requirement("Title en", ("rich_text",)),
        Requirement("Title zh", ("rich_text",)),
        Requirement("Description en", ("rich_text",),
                    note="frontmatter description / meta description"),
        Requirement("Description zh", ("rich_text",)),
        # -- new: series identity and episode
        Requirement("Series", ("select", "status"),
                    note="notion_ordering.series_key is Category today: a genre"),
        # -- new: media or an explicit text-only marker
        Requirement("Content kind", ("select",),
                    ("Text only", "Video", "Images", "Carousel"),
                    note="Text only replaces 'no Media yet' being ambiguous"),
        Requirement("Media", ("files",),
                    note="video/images reference; empty for Text only rows"),
        # -- new: fan-out targets
        Requirement("Platforms", ("multi_select",), REQUIRED_PLATFORM_OPTIONS,
                    note="empty Platforms is the new 'never publish' gate"),
        Requirement("Manual platforms", ("multi_select",),
                    ("OnlyFans", "Fansly", "JustForFans"), required=False),
        Requirement("NSFW blurb", ("rich_text",), required=False,
                    note="canonical adult-platform description"),
        Requirement("Platform overrides", ("rich_text",), required=False,
                    note="only where one platform needs different wording"),
        Requirement("Tags", ("multi_select",), required=False),
    )


# ---------------------------------------------------------------------------
# schema reading
# ---------------------------------------------------------------------------
def _redact(value: Any) -> str:
    return _SECRET.sub("<redacted>", " ".join(str(value).split()))[:600]


def _normalise_live(database: dict) -> dict[str, dict]:
    """``{property name: {type, options}}`` from a GET /databases response."""

    schema: dict[str, dict] = {}
    for name, spec in (database.get("properties") or {}).items():
        ptype = str(spec.get("type") or "")
        options: list[str] = []
        if ptype in ("select", "status", "multi_select"):
            options = [str(option.get("name")) for option in (spec.get(ptype) or {}).get("options") or []]
        schema[name] = {"type": ptype, "options": options}
    return schema


def _normalise_snapshot(section: dict) -> dict[str, dict]:
    """Same shape, from the ``schema-snapshot.json`` this repo stages."""

    schema: dict[str, dict] = {}
    for prop in section.get("properties") or []:
        schema[str(prop["name"])] = {
            "type": str(prop.get("type") or ""),
            "options": [str(option.get("name")) for option in prop.get("options") or []],
        }
    return schema


def _live_schema(accessor, db_id: str) -> tuple[dict, str, str]:
    """(database object, title, schema) for one live database."""

    getter = getattr(accessor, "_request", None)
    if getter is None:  # pragma: no cover - the accessor is in the same repo
        raise RuntimeError("NotionAccessor has no _request(); cannot read the schema")
    database = getter("GET", f"/databases/{db_id}")
    title = "".join(part.get("plain_text", "") for part in database.get("title") or []).strip()
    return database, title, _normalise_live(database)


# ---------------------------------------------------------------------------
# checks
# ---------------------------------------------------------------------------
def check_schema(schema: dict[str, dict], reqs: Iterable[Requirement]) -> list[Finding]:
    findings: list[Finding] = []
    for req in reqs:
        expected_types = " | ".join(req.types)
        present = schema.get(req.name)
        if present is None:
            findings.append(Finding(
                req.name, expected_types, "-",
                "gap" if req.required else "warn",
                "missing" + (f" ({req.note})" if req.note else ""),
            ))
            continue
        actual = str(present["type"])
        if actual not in req.types:
            findings.append(Finding(req.name, expected_types, actual, "gap",
                                    f"type mismatch{'; ' + req.note if req.note else ''}"))
            continue
        if req.options:
            have = [str(option) for option in present["options"]]
            haystack = {option.lower() for option in have} if req.options_ci else set(have)
            missing = [option for option in req.options if option.lower() not in haystack] \
                if req.options_ci else [option for option in req.options if option not in haystack]
            if missing:
                findings.append(Finding(
                    req.name, expected_types, actual,
                    "gap" if req.required else "warn",
                    "missing option(s): " + ", ".join(missing),
                ))
                continue
        findings.append(Finding(req.name, expected_types, actual, "ok", ""))
    # Which of the pipeline's platform ids are actually selectable. Advisory: a
    # database may legitimately want a subset, and options are added by hand.
    platforms = schema.get("Platforms")
    if platforms is not None and platforms["type"] == "multi_select":
        absent = [name for name in PIPELINE_PLATFORMS if name not in platforms["options"]]
        findings.append(Finding(
            "Platforms (coverage)",
            f"{len(PIPELINE_PLATFORMS)} ids in myUtils.profiles",
            f"{len(platforms['options'])} option(s)",
            "warn" if absent else "ok",
            ("not selectable yet: " + ", ".join(absent)) if absent else "",
        ))
    return findings


def _query_rows(accessor, db_id: str) -> list[dict]:
    rows: list[dict] = []
    cursor: str | None = None
    while True:
        body: dict[str, Any] = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        page = accessor._request("POST", f"/databases/{db_id}/query", body)
        rows.extend(page.get("results") or [])
        if not page.get("has_more"):
            return rows
        cursor = page.get("next_cursor")


def _plain(rich: Any) -> str:
    return "".join(part.get("plain_text", "") for part in rich or [])


def _value(spec: dict) -> Any:
    """A row property reduced to something comparable, without the raw payload."""

    ptype = spec.get("type")
    raw = spec.get(ptype)
    if ptype in ("title", "rich_text"):
        return _plain(raw)
    if ptype in ("select", "status"):
        return (raw or {}).get("name") or ""
    if ptype == "multi_select":
        return [str(option.get("name")) for option in raw or []]
    if ptype == "number":
        return raw
    if ptype == "files":
        return [item for item in raw or []]
    if ptype == "formula":
        return (raw or {}).get("string") or (raw or {}).get("number")
    return raw


def _page_has_text(accessor, page_id: str, *, max_blocks: int = 200) -> bool:
    """True when a page body carries at least one non-empty text block."""

    text_types = ("paragraph", "heading_1", "heading_2", "heading_3",
                  "bulleted_list_item", "numbered_list_item", "quote", "code")
    cursor: str | None = None
    seen = 0
    while True:
        path = f"/blocks/{page_id}/children?page_size=100"
        if cursor:
            path += f"&start_cursor={cursor}"
        payload = accessor._request("GET", path)
        for block in payload.get("results") or []:
            seen += 1
            kind = str(block.get("type") or "")
            if kind in text_types and _plain((block.get(kind) or {}).get("rich_text")).strip():
                return True
            if seen >= max_blocks:
                return False
        if not payload.get("has_more"):
            return False
        cursor = payload.get("next_cursor")


def check_rows(accessor, db_id: str, *, check_bodies: bool, body_checks: int) -> tuple[list[Finding], dict]:
    """Row-level findings plus the counts reported in the plan document."""

    pages = _query_rows(accessor, db_id)
    rows = [{name: _value(spec) for name, spec in (page.get("properties") or {}).items()}
            for page in pages]
    findings: list[Finding] = []

    by_status: dict[str, int] = {}
    by_types: dict[str, int] = {}
    numbered: list[tuple[str, float, str]] = []
    with_media_property = sum(1 for page in pages if "Media" in (page.get("properties") or {}))

    for page, row in zip(pages, rows):
        status = str(row.get("publish") or "")
        kind = str(row.get("Types") or "")
        by_status[status] = by_status.get(status, 0) + 1
        by_types[kind] = by_types.get(kind, 0) + 1
        order = row.get("Film order")
        if isinstance(order, (int, float)) and not isinstance(order, bool):
            numbered.append((str(row.get("Series") or ""), float(order), str(page.get("id") or "")))

    stats = {
        "rows": len(rows),
        "by_status": by_status,
        "by_types": by_types,
        "has_featureimg": sum(1 for row in rows if row.get("Featureimg")),
        "has_film_order": len(numbered),
        "fractional_film_order": sum(1 for _, order, _ in numbered if order != int(order)),
        "has_media_property": bool(with_media_property),
    }

    # Numbered rows with no Series: two series that restart their numbering
    # cannot be told apart, and notion_ordering compares them as one.
    ungrouped = sum(1 for series, _, _ in numbered if not series)
    if numbered and ungrouped:
        findings.append(Finding(
            "Series", "set on every numbered row", f"{ungrouped} empty", "warn",
            "the episode guard groups by Series; ungrouped numbered rows can "
            "collide with another series' numbering",
        ))

    collisions: dict[tuple[str, float], int] = {}
    for series, order, _ in numbered:
        collisions[(series, order)] = collisions.get((series, order), 0) + 1
    duplicated = {key: count for key, count in collisions.items() if count > 1}
    if duplicated:
        findings.append(Finding(
            "Film order", "unique within a Series", f"{len(duplicated)} duplicate(s)", "warn",
            "same (Series, Film order): " + ", ".join(
                f"{series or '(no series)'}@{order:g}" for series, order in sorted(duplicated)),
        ))

    # Scaffolding rows must not be publishable once Platforms is the gate.
    scaffolding = [row for row in rows if str(row.get("Types") or "").strip().lower() in accessors.SKIP_TYPES]
    has_platforms = any("Platforms" in (page.get("properties") or {}) for page in pages[:1])
    if has_platforms:
        scheduled_scaffolding = [row for row in scaffolding if row.get("Platforms")]
        if scheduled_scaffolding:
            findings.append(Finding(
                "Platforms", "empty on Prompts/Site Settings rows",
                f"{len(scheduled_scaffolding)} set", "gap",
                "scaffolding rows would be scheduled although is_publishable() "
                "only checks Types",
            ))

    # Rows the scheduler would pick up must be complete enough to build a job.
    pending = [row for row in rows if str(row.get("publish") or "") == accessors.FINISHED_UNPUBLISHED]
    required_for_job = ("Locales", "Platforms", "Rating", "Content kind", "Slug")
    incomplete = [row for row in pending
                  if any(not row.get(name) for name in required_for_job)]
    if pending and incomplete:
        findings.append(Finding(
            "pending rows", "Locales/Platforms/Rating/Content kind/Slug set",
            f"{len(incomplete)}/{len(pending)} incomplete", "gap",
            "the scheduler cannot build a JobSpec from these rows",
        ))
    if pending:
        if not any(row.get("Locales") for row in pending):
            findings.append(Finding(
                "Locales", "set on publishable rows", "0 of %d pending" % len(pending), "gap",
                "language would have to be guessed from the title",
            ))
        if check_bodies:
            missing_body = 0
            inspected = 0
            for page, row in zip(pages, rows):
                if inspected >= body_checks:
                    break
                if str(row.get("publish") or "") != accessors.FINISHED_UNPUBLISHED:
                    continue
                inspected += 1
                if not _page_has_text(accessor, str(page.get("id") or "")):
                    missing_body += 1
            if missing_body:
                findings.append(Finding(
                    "page body", "text blocks present", f"{missing_body} empty", "gap",
                    "tools/notion_schedule.py enqueues row['content'], which is "
                    "read from properties only - not fetch_page_text()",
                ))
    elif rows:
        # Not a schema gap, but the reason a green audit still queues nothing.
        findings.append(Finding(
            "publish", f"rows in {accessors.FINISHED_UNPUBLISHED}", "0 rows", "warn",
            "the scheduler queries only this option; every row is 草搞 or "
            f"{accessors.FINISHED_PUBLISHED}",
        ))
    return findings, stats


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------
def _print_report(report: DatabaseReport, *, quiet: bool) -> None:
    print(f"\n{report.key}  {report.title or '(untitled database)'}  {report.db_id}")
    if not quiet:
        print(f"  {'property':<22} {'expected':<28} {'actual':<14} verdict")
        print(f"  {'-' * 22} {'-' * 28} {'-' * 14} {'-' * 40}")
        for finding in report.findings:
            verdict = {"ok": "OK", "gap": "GAP", "warn": "WARN"}[finding.status]
            if finding.detail:
                verdict = f"{verdict} {finding.detail}"
            print(f"  {finding.name:<22} {finding.expected:<28} {finding.actual:<14} {verdict}")
    for finding in report.row_findings:
        verdict = "GAP" if finding.status == "gap" else "WARN"
        print(f"  rows: {finding.name}: {finding.expected} -> {finding.actual} [{verdict}] {finding.detail}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", choices=("nw", "sw", "both"), default="both")
    parser.add_argument("--rows", action="store_true",
                        help="also audit rows (counts, gates, page bodies); read-only query")
    parser.add_argument("--no-body-check", action="store_true",
                        help="skip the per-page block fetch used by --rows")
    parser.add_argument("--body-checks", type=int, default=25,
                        help="how many pending pages to inspect for a body (default 25)")
    parser.add_argument("--from-json", type=Path,
                        help="audit a saved schema snapshot instead of the live API")
    parser.add_argument("--quiet", action="store_true", help="print the summary only")
    args = parser.parse_args(argv)
    if _IMPORT_ERROR is not None:
        print(f"error: cannot import myUtils/tools.notion from {REPO_ROOT}: "
              f"{_redact(_IMPORT_ERROR)}", file=sys.stderr)
        return 1

    targets = ("nw", "sw") if args.db == "both" else (args.db,)
    accessor = None
    snapshot: dict | None = None
    if args.from_json:
        try:
            snapshot = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"error: cannot read snapshot {args.from_json}: {_redact(exc)}", file=sys.stderr)
            return 1
    else:
        try:
            accessor = accessors.NotionAccessor()
        except Exception as exc:  # noqa: BLE001 - never let the token leak
            print(f"error: {_redact(exc)}", file=sys.stderr)
            return 1

    reports: list[DatabaseReport] = []
    for key in targets:
        db_id = notion_posting.NW_DB_ID if key == "nw" else notion_posting.SW_DB_ID
        try:
            if snapshot is not None:
                section = (snapshot.get("databases") or {}).get(key) or {}
                if not section:
                    raise RuntimeError(f"no '{key}' section in {args.from_json}")
                title = str(section.get("title") or "")
                schema = _normalise_snapshot(section)
            else:
                _, title, schema = _live_schema(accessor, db_id)
        except Exception as exc:  # noqa: BLE001
            print(f"error: {key}: {_redact(exc)}", file=sys.stderr)
            return 1
        report = DatabaseReport(key=key, title=title, db_id=db_id)
        report.findings = check_schema(schema, requirements())
        if args.rows:
            if accessor is None:
                print("error: --rows needs the live API (do not combine with --from-json)",
                      file=sys.stderr)
                return 1
            try:
                report.row_findings, stats = check_rows(
                    accessor, db_id,
                    check_bodies=not args.no_body_check,
                    body_checks=int(args.body_checks),
                )
            except Exception as exc:  # noqa: BLE001
                print(f"error: {key}: {_redact(exc)}", file=sys.stderr)
                return 1
            print(f"{key} rows: {json.dumps(stats, ensure_ascii=False, sort_keys=True)}")
        reports.append(report)

    for report in reports:
        _print_report(report, quiet=args.quiet)

    gaps = sum(len(report.gaps) for report in reports)
    warnings = sum(len(report.warnings) for report in reports)
    ok = sum(1 for report in reports for finding in report.findings if finding.status == "ok")
    print(f"\n{len(reports)} database(s): {ok} property check(s) OK, "
          f"{gaps} gap(s), {warnings} warning(s)")
    if gaps:
        print("schema gaps: see docs/notion-field-mapping.md (migration steps 1-6)")
        return 2
    print("schema complete for the notion -> multi-platform fan-out")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
