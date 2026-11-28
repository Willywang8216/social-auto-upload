"""Profile and Account model + platform registry.

A Profile represents a person or brand. Each Profile owns many Accounts, and a
Profile may own more than one account on the same platform (e.g. two Medium
identities under one brand).

This module is the single source of truth for resolving a cookie/storage-state
file from a (profile, platform, account_name) tuple. Both the Flask backend and
the `sau` CLI go through it so account files stop drifting between the two.

The implementation is deliberately self-contained: SQLite + dataclasses, no ORM.
That keeps the dependency surface flat and matches the rest of the project.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

from utils.conf_defaults import BASE_DIR, default_db_path
from myUtils import config_crypto

DB_PATH = default_db_path()
COOKIE_ROOT = Path(BASE_DIR) / "cookies"


# Platform identifiers used everywhere (DB rows, CLI, REST). Adding a platform
# here is the only change required to make it visible to the registry.
PLATFORM_DOUYIN = "douyin"
PLATFORM_KUAISHOU = "kuaishou"
PLATFORM_XIAOHONGSHU = "xiaohongshu"
PLATFORM_TENCENT = "tencent"
PLATFORM_BILIBILI = "bilibili"
PLATFORM_TIKTOK = "tiktok"
PLATFORM_BAIJIAHAO = "baijiahao"
PLATFORM_MEDIUM = "medium"
PLATFORM_SUBSTACK = "substack"
PLATFORM_TWITTER = "twitter"
PLATFORM_FACEBOOK = "facebook"
PLATFORM_INSTAGRAM = "instagram"
PLATFORM_REDDIT = "reddit"
PLATFORM_TELEGRAM = "telegram"
PLATFORM_YOUTUBE = "youtube"
PLATFORM_THREADS = "threads"
PLATFORM_DISCORD = "discord"
PLATFORM_PATREON = "patreon"
PLATFORM_TEACHING_BLOG = "teaching_blog"
PLATFORM_NW_SW_BLOG = "nw_sw_blog"
PLATFORM_BLUESKY = "bluesky"

SUPPORTED_PLATFORMS: tuple[str, ...] = (
    PLATFORM_DOUYIN,
    PLATFORM_KUAISHOU,
    PLATFORM_XIAOHONGSHU,
    PLATFORM_TENCENT,
    PLATFORM_BILIBILI,
    PLATFORM_TIKTOK,
    PLATFORM_BAIJIAHAO,
    PLATFORM_MEDIUM,
    PLATFORM_SUBSTACK,
    PLATFORM_TWITTER,
    PLATFORM_FACEBOOK,
    PLATFORM_INSTAGRAM,
    PLATFORM_REDDIT,
    PLATFORM_TELEGRAM,
    PLATFORM_YOUTUBE,
    PLATFORM_THREADS,
    PLATFORM_DISCORD,
    PLATFORM_PATREON,
    PLATFORM_TEACHING_BLOG,
    PLATFORM_NW_SW_BLOG,
    PLATFORM_BLUESKY,
)

# Legacy numeric platform codes still used by the Flask backend's `type` column.
# Kept here so a future cleanup can remove them in one place.
LEGACY_PLATFORM_CODE_TO_SLUG = {
    1: PLATFORM_XIAOHONGSHU,
    2: PLATFORM_TENCENT,
    3: PLATFORM_DOUYIN,
    4: PLATFORM_KUAISHOU,
    5: PLATFORM_MEDIUM,
    6: PLATFORM_SUBSTACK,
    7: PLATFORM_TWITTER,
}
LEGACY_PLATFORM_SLUG_TO_CODE = {v: k for k, v in LEGACY_PLATFORM_CODE_TO_SLUG.items()}


_SLUG_PATTERN = re.compile(r"[^a-z0-9]+")


def slugify(value: str) -> str:
    cleaned = _SLUG_PATTERN.sub("-", value.strip().lower()).strip("-")
    if not cleaned:
        raise ValueError(f"Cannot derive slug from value: {value!r}")
    return cleaned


@dataclass(slots=True)
class Profile:
    id: int
    name: str
    slug: str
    description: str = ""
    settings: dict | None = None
    created_at: str | None = None
    updated_at: str | None = None
    # SocialUpload extended fields
    default_language: str = "en"
    timezone: str = "UTC"
    system_prompt: str = ""
    writing_style_prompt: str = ""
    contact_details: str = ""
    default_cta: str = ""
    default_hashtags: str = ""
    default_link: str = ""
    watermark_config_id: int | None = None
    google_sheet_folder_id: str = ""
    # Per-variant brand identity. ``variant`` is 'nsfw' | 'sfw' | None; the
    # brand surface lives in dedicated columns (not settings_json) so it can be
    # queried, validated and seeded by scripts/seed_brand_watermarks.py.
    variant: str | None = None
    bio_links: list[dict] = field(default_factory=list)
    brand_domain: str = ""
    watermark_text: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(slots=True)
class Account:
    id: int
    profile_id: int
    platform: str
    account_name: str
    cookie_path: str
    auth_type: str = "cookie"
    config: dict | None = None
    enabled: bool = True
    status: int = 0
    last_checked_at: str | None = None
    created_at: str | None = None
    # Operator-defined display label (shown in the UI next to account_name).
    nickname: str = ""
    # Operator-defined group/segment tag for filtering the Accounts tab.
    account_group: str = ""
    # Profile metadata (joined from the profiles table when available) so the
    # UI can show "Profile: NW" without a second roundtrip.
    profile_name: str = ""
    profile_slug: str = ""
    # Used by credential CAS / OAuth binding; never changed by maintenance.
    workspace_id: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@contextmanager
def _connect(db_path: Path = DB_PATH) -> Iterator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Wait out a concurrent writer (the publish worker) instead of failing the
    # read outright; see the matching note in myUtils.jobs._connect.
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    try:
        yield conn
    finally:
        conn.close()


def _chunk(values: Sequence[int], size: int = 400) -> Iterator[Sequence[int]]:
    """Split ids for ``IN (...)`` clauses; SQLite's variable limit is the cap."""
    for start in range(0, len(values), size):
        yield values[start:start + size]


_PROFILE_FIELDS = {f.name for f in fields(Profile)}
_ACCOUNT_FIELDS = {f.name for f in fields(Account)}


def _decode_bio_links(raw: object) -> list[dict]:
    """Decode ``profiles.bio_links_json`` into a list.

    A malformed JSON value (or a JSON value that is not an array) reads as an
    empty list: a corrupt link-in-bio blob must not make the whole profile
    unreadable. Missing/NULL also reads as ``[]`` so pre-migration rows and
    freshly inserted defaults share one shape.
    """
    if raw in (None, ""):
        return []
    if isinstance(raw, (list, tuple)):
        return list(raw)
    try:
        decoded = json.loads(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return []
    return list(decoded) if isinstance(decoded, list) else []


def _row_to_profile(row: sqlite3.Row) -> Profile:
    payload = {key: row[key] for key in row.keys()}
    payload["settings"] = json.loads(payload.pop("settings_json", "{}") or "{}")
    payload["bio_links"] = _decode_bio_links(payload.pop("bio_links_json", None))
    # Pre-migration rows (or a writer that left NULLs) still produce the
    # dataclass' plain ``str`` brand fields.
    payload["variant"] = payload.get("variant") or None
    payload["brand_domain"] = payload.get("brand_domain") or ""
    payload["watermark_text"] = payload.get("watermark_text") or ""
    # Filter to declared fields so schema additions (e.g. workspace_id) don't
    # break construction — the tenancy columns are handled by the ORM layer.
    payload = {k: v for k, v in payload.items() if k in _PROFILE_FIELDS}
    return Profile(**payload)


def _row_to_account(row: sqlite3.Row) -> Account:
    payload = {key: row[key] for key in row.keys()}
    # Decrypt any at-rest-encrypted secret values (no-op unless
    # SAU_CONFIG_ENCRYPTION_KEY is set) so consumers always see plaintext.
    payload["config"] = config_crypto.decrypt_config_secrets(
        json.loads(payload.pop("config_json", "{}") or "{}")
    )
    payload["enabled"] = bool(payload.get("enabled", 1))
    # Pre-migration rows may have NULL for the new operator columns; coerce
    # to empty strings so the dataclass type stays simple.
    payload["nickname"] = payload.get("nickname") or ""
    payload["account_group"] = payload.get("account_group") or ""
    # When ``list_accounts`` JOINs on the profiles table we get the human
    # profile name and slug attached; downstream payloads surface them so the
    # UI can show "Profile: NW" instead of "Profile: default".
    payload["profile_name"] = payload.get("profile_name") or ""
    payload["profile_slug"] = payload.get("profile_slug") or ""
    payload = {k: v for k, v in payload.items() if k in _ACCOUNT_FIELDS}
    return Account(**payload)


DIRECT_PUBLISH_PLATFORMS: frozenset[str] = frozenset(
    {
        PLATFORM_DOUYIN,
        PLATFORM_KUAISHOU,
        PLATFORM_XIAOHONGSHU,
        PLATFORM_TENCENT,
        PLATFORM_BILIBILI,
        PLATFORM_TIKTOK,
        PLATFORM_BAIJIAHAO,
        PLATFORM_MEDIUM,
        PLATFORM_SUBSTACK,
        PLATFORM_TWITTER,
        PLATFORM_FACEBOOK,
        PLATFORM_INSTAGRAM,
        PLATFORM_REDDIT,
        PLATFORM_TELEGRAM,
        PLATFORM_YOUTUBE,
        PLATFORM_THREADS,
        PLATFORM_DISCORD,
        PLATFORM_TEACHING_BLOG,
        PLATFORM_NW_SW_BLOG,
        PLATFORM_BLUESKY,
    }
)

SHEET_EXPORT_PLATFORMS: frozenset[str] = frozenset(
    {
        PLATFORM_FACEBOOK,
        PLATFORM_INSTAGRAM,
        PLATFORM_TWITTER,
        PLATFORM_YOUTUBE,
        PLATFORM_TIKTOK,
        PLATFORM_THREADS,
        PLATFORM_REDDIT,
    }
)

COOKIE_REQUIRED_PLATFORMS: frozenset[str] = frozenset(
    {
        PLATFORM_DOUYIN,
        PLATFORM_KUAISHOU,
        PLATFORM_XIAOHONGSHU,
        PLATFORM_TENCENT,
        PLATFORM_BILIBILI,
        PLATFORM_BAIJIAHAO,
        PLATFORM_MEDIUM,
        PLATFORM_SUBSTACK,
        PLATFORM_PATREON,
    }
)

OAUTH_DEFAULT_PLATFORMS: frozenset[str] = frozenset(
    {
        PLATFORM_TIKTOK,
        PLATFORM_FACEBOOK,
        PLATFORM_INSTAGRAM,
        PLATFORM_THREADS,
        PLATFORM_YOUTUBE,
        PLATFORM_TWITTER,
    }
)


def platform_requires_cookie(platform: str) -> bool:
    if platform not in SUPPORTED_PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform!r}")
    return platform in COOKIE_REQUIRED_PLATFORMS


def platform_defaults_to_oauth(platform: str) -> bool:
    if platform not in SUPPORTED_PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform!r}")
    return platform in OAUTH_DEFAULT_PLATFORMS


def platform_supports_direct_publish(platform: str) -> bool:
    if platform not in SUPPORTED_PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform!r}")
    return platform in DIRECT_PUBLISH_PLATFORMS


def platform_supports_sheet_export(platform: str) -> bool:
    if platform not in SUPPORTED_PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform!r}")
    return platform in SHEET_EXPORT_PLATFORMS


# Auth-mode spellings an operator or the UI may store. Resolved to a canonical
# "cookie" / "api" so every comparison (refreshability, dispatch, maintenance)
# agrees. See ``effective_auth_type``.
_COOKIE_AUTH_MODES = frozenset({"cookie", "cookies", "browser", "storage_state"})
_API_AUTH_MODES = frozenset({"api", "oauth", "oauth2"})


def effective_auth_type(
    config: dict | None, auth_type: str | None, platform: str | None = None
) -> str:
    """Normalize an account's auth mode to ``"cookie"`` or ``"api"``.

    The mode is stored under a platform-specific key (``twitterAuthType`` /
    ``redditAuthType``) on some rows and only under the generic ``auth_type``
    column on others, and its casing is whatever the operator typed. Every
    consumer used to compare the raw value case-sensitively, so ``"API"``
    skipped refresh and a cookie account with no platform key was treated as
    refreshable — both produce recurring OAuth failures. Resolve once, here.
    """
    if not isinstance(config, dict):
        config = {}
    keys: list[str] = []
    if platform:
        keys.append(f"{platform}AuthType")
    keys.extend(("authType", "authMode"))
    raw = ""
    for key in keys:
        value = config.get(key)
        if value not in (None, ""):
            raw = str(value)
            break
    if not raw:
        raw = str(auth_type or "")
    normalized = raw.strip().lower()
    if normalized in _COOKIE_AUTH_MODES:
        return "cookie"
    if normalized in _API_AUTH_MODES:
        return "api"
    return normalized


def resolve_cookie_path(platform: str, profile_slug: str, account_name: str) -> Path:
    """Filesystem location for a (platform, profile, account) cookie file.

    Layout: cookies/<platform>/<profile_slug>/<account_name>.json
    """

    if platform not in SUPPORTED_PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform!r}")
    safe_account = slugify(account_name)
    path = COOKIE_ROOT / platform / profile_slug / f"{safe_account}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


# --------------------------- Profile CRUD ---------------------------


def create_profile(
    name: str,
    description: str = "",
    *,
    settings: dict | None = None,
    workspace_id: str | None = None,
    db_path: Path = DB_PATH,
) -> Profile:
    slug = slugify(name)
    with _connect(db_path) as conn:
        if workspace_id is not None:
            cursor = conn.execute(
                """
                INSERT INTO profiles (name, slug, description, settings_json, workspace_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    name.strip(),
                    slug,
                    description.strip(),
                    json.dumps(settings or {}, ensure_ascii=False),
                    workspace_id,
                ),
            )
        else:
            cursor = conn.execute(
                """
                INSERT INTO profiles (name, slug, description, settings_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    name.strip(),
                    slug,
                    description.strip(),
                    json.dumps(settings or {}, ensure_ascii=False),
                ),
            )
        conn.commit()
        profile_id = cursor.lastrowid
    return get_profile(profile_id, workspace_id=workspace_id, db_path=db_path)


def get_profile(profile_id: int, *, workspace_id: str | None = None, db_path: Path = DB_PATH) -> Profile:
    """Fetch a profile. When ``workspace_id`` is given, a profile that belongs to
    another workspace is treated as not found (tenant isolation)."""
    with _connect(db_path) as conn:
        if workspace_id is not None:
            row = conn.execute(
                "SELECT * FROM profiles WHERE id = ? AND workspace_id = ?",
                (profile_id, workspace_id),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM profiles WHERE id = ?", (profile_id,)
            ).fetchone()
    if row is None:
        raise LookupError(f"Profile not found: id={profile_id}")
    return _row_to_profile(row)


def get_profiles_by_ids(
    profile_ids: Iterable[int],
    *,
    workspace_id: str | None = None,
    db_path: Path = DB_PATH,
) -> dict[int, Profile]:
    """Batch form of :func:`get_profile`; missing ids are absent from the map."""
    ids = sorted({int(profile_id) for profile_id in profile_ids})
    if not ids:
        return {}
    found: dict[int, Profile] = {}
    with _connect(db_path) as conn:
        for chunk in _chunk(ids):
            placeholders = ",".join("?" * len(chunk))
            query = f"SELECT * FROM profiles WHERE id IN ({placeholders})"
            params: list = list(chunk)
            if workspace_id is not None:
                query += " AND workspace_id = ?"
                params.append(workspace_id)
            for row in conn.execute(query, params):
                profile = _row_to_profile(row)
                found[profile.id] = profile
    return found


def get_profile_by_slug(slug: str, *, db_path: Path = DB_PATH) -> Profile:
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM profiles WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        raise LookupError(f"Profile not found: slug={slug!r}")
    return _row_to_profile(row)


def list_profiles(*, workspace_id: str | None = None, db_path: Path = DB_PATH) -> list[Profile]:
    with _connect(db_path) as conn:
        if workspace_id is not None:
            rows = conn.execute(
                "SELECT * FROM profiles WHERE workspace_id = ? ORDER BY name",
                (workspace_id,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM profiles ORDER BY name").fetchall()
    return [_row_to_profile(row) for row in rows]


def update_profile(
    profile_id: int,
    *,
    name: str | None = None,
    description: str | None = None,
    settings: dict | None = None,
    workspace_id: str | None = None,
    db_path: Path = DB_PATH,
    **extra_fields,
) -> Profile:
    """Update a profile. Supports name, description, settings, and any extended column.

    When ``workspace_id`` is given, a profile owned by another workspace raises
    ``LookupError`` and is left untouched (tenant isolation)."""
    _EXTENDED_FIELDS = {
        "default_language", "timezone", "system_prompt", "writing_style_prompt",
        "contact_details", "default_cta", "default_hashtags", "default_link",
        "watermark_config_id", "google_sheet_folder_id",
        # Per-variant brand identity (migration 0029); ``bio_links`` is the
        # decoded list and is persisted to ``bio_links_json`` below.
        "variant", "bio_links", "brand_domain", "watermark_text",
    }
    current = get_profile(profile_id, workspace_id=workspace_id, db_path=db_path)
    next_name = current.name if name is None else name.strip()
    next_description = current.description if description is None else description.strip()
    next_settings = current.settings if settings is None else settings
    next_slug = current.slug if name is None else slugify(next_name)
    now = datetime.now(tz=timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")

    # Build SET clause with extended fields
    set_parts = ["name = ?", "slug = ?", "description = ?", "settings_json = ?", "updated_at = ?"]
    values = [next_name, next_slug, next_description, json.dumps(next_settings or {}, ensure_ascii=False), now]
    for field_name, value in extra_fields.items():
        if field_name not in _EXTENDED_FIELDS:
            continue
        column = field_name
        if field_name == "bio_links":
            column = "bio_links_json"
            value = json.dumps(value if isinstance(value, (list, dict)) else [], ensure_ascii=False)
        set_parts.append(f"{column} = ?")
        values.append(value)
    values.append(profile_id)

    with _connect(db_path) as conn:
        conn.execute(
            f"UPDATE profiles SET {', '.join(set_parts)} WHERE id = ?",
            values,
        )
        conn.commit()
    return get_profile(profile_id, workspace_id=workspace_id, db_path=db_path)


def delete_profile(profile_id: int, *, workspace_id: str | None = None, db_path: Path = DB_PATH) -> None:
    """Delete a profile. When ``workspace_id`` is given, a profile owned by
    another workspace raises ``LookupError`` and is left intact."""
    if workspace_id is not None:
        # Confirm ownership before deleting (foreign profile -> LookupError -> 404).
        get_profile(profile_id, workspace_id=workspace_id, db_path=db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        refs = [f"account:{row[0]}" for row in conn.execute("SELECT id FROM accounts WHERE profile_id=?", (profile_id,))]
        _block_deleted_account_targets(conn, refs)
        conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
        conn.commit()


# --------------------------- Account CRUD ---------------------------


def add_account(
    profile_id: int,
    platform: str,
    account_name: str,
    *,
    cookie_path: str | Path | None = None,
    auth_type: str = "cookie",
    config: dict | None = None,
    enabled: bool = True,
    status: int = 0,
    nickname: str = "",
    account_group: str = "",
    db_path: Path = DB_PATH,
) -> Account:
    if platform not in SUPPORTED_PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform!r}")

    profile = get_profile(profile_id, db_path=db_path)
    if cookie_path is not None:
        resolved_path = str(Path(cookie_path))
    elif auth_type == "cookie" or platform_requires_cookie(platform):
        resolved_path = str(resolve_cookie_path(platform, profile.slug, account_name))
    else:
        resolved_path = ""

    with _connect(db_path) as conn:
        # Accounts inherit their parent profile's workspace so ownership stays
        # consistent regardless of which mode created the profile. NULL for
        # legacy profiles (assigned later by the backfill).
        parent_ws_row = conn.execute(
            "SELECT workspace_id FROM profiles WHERE id = ?", (profile_id,)
        ).fetchone()
        parent_workspace_id = parent_ws_row[0] if parent_ws_row else None
        cursor = conn.execute(
            """
            INSERT INTO accounts (
                profile_id,
                platform,
                account_name,
                cookie_path,
                auth_type,
                config_json,
                enabled,
                status,
                nickname,
                account_group,
                workspace_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile_id,
                platform,
                account_name.strip(),
                resolved_path,
                auth_type,
                json.dumps(config_crypto.encrypt_config_secrets(config or {}), ensure_ascii=False),
                int(enabled),
                status,
                nickname.strip(),
                account_group.strip(),
                parent_workspace_id,
            ),
        )
        conn.commit()
        account_id = cursor.lastrowid
    return get_account(account_id, db_path=db_path)


def get_account(account_id: int, *, workspace_id: str | None = None, db_path: Path = DB_PATH) -> Account:
    """Fetch an account. When ``workspace_id`` is given, an account that belongs
    to another workspace is treated as not found (tenant isolation)."""
    with _connect(db_path) as conn:
        if workspace_id is not None:
            row = conn.execute(
                "SELECT accounts.*, profiles.name AS profile_name, profiles.slug AS profile_slug "
                "FROM accounts LEFT JOIN profiles ON profiles.id = accounts.profile_id "
                "WHERE accounts.id = ? AND accounts.workspace_id = ?",
                (account_id, workspace_id),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT accounts.*, profiles.name AS profile_name, profiles.slug AS profile_slug "
                "FROM accounts LEFT JOIN profiles ON profiles.id = accounts.profile_id "
                "WHERE accounts.id = ?",
                (account_id,),
            ).fetchone()
    if row is None:
        raise LookupError(f"Account not found: id={account_id}")
    return _row_to_account(row)


def get_accounts_by_ids(
    account_ids: Iterable[int],
    *,
    workspace_id: str | None = None,
    db_path: Path = DB_PATH,
) -> dict[int, Account]:
    """Batch form of :func:`get_account` (same profiles JOIN), keyed by id.

    The queue/calendar payloads resolve an account per post-account and per
    target, so a single request asked for the same handful of accounts
    thousands of times. Missing ids are absent from the map.
    """
    ids = sorted({int(account_id) for account_id in account_ids})
    if not ids:
        return {}
    found: dict[int, Account] = {}
    with _connect(db_path) as conn:
        for chunk in _chunk(ids):
            placeholders = ",".join("?" * len(chunk))
            query = (
                "SELECT accounts.*, profiles.name AS profile_name, "
                "profiles.slug AS profile_slug "
                "FROM accounts LEFT JOIN profiles ON profiles.id = accounts.profile_id "
                f"WHERE accounts.id IN ({placeholders})"
            )
            params: list = list(chunk)
            if workspace_id is not None:
                query += " AND accounts.workspace_id = ?"
                params.append(workspace_id)
            for row in conn.execute(query, params):
                account = _row_to_account(row)
                found[account.id] = account
    return found


def find_account(
    profile_id: int, platform: str, account_name: str, *, db_path: Path = DB_PATH
) -> Account | None:
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT accounts.*, profiles.name AS profile_name, profiles.slug AS profile_slug
            FROM accounts LEFT JOIN profiles ON profiles.id = accounts.profile_id
            WHERE accounts.profile_id = ? AND platform = ? AND account_name = ?
            """,
            (profile_id, platform, account_name),
        ).fetchone()
    return _row_to_account(row) if row else None


def list_accounts(
    *,
    profile_id: int | None = None,
    platform: str | None = None,
    enabled: bool | None = None,
    account_group: str | None = None,
    search: str | None = None,
    workspace_id: str | None = None,
    db_path: Path = DB_PATH,
) -> list[Account]:
    """List accounts for the optional filters.

    ``search`` is a case-insensitive substring matched against either
    ``nickname`` or ``account_name`` (UI surfaces both, so the operator can
    find accounts by either label). Whitespace is trimmed; an empty / blank
    ``search`` is treated as no filter.

    The query JOINs the ``profiles`` table so callers get the human-friendly
    profile name and slug attached to each row — without that the UI shows
    "default" everywhere and operators can't tell which profile owns the
    account they're looking at.
    """
    query = (
        "SELECT accounts.*, profiles.name AS profile_name, profiles.slug AS profile_slug "
        "FROM accounts LEFT JOIN profiles ON profiles.id = accounts.profile_id"
    )
    clauses: list[str] = []
    params: list[object] = []
    if profile_id is not None:
        clauses.append("accounts.profile_id = ?")
        params.append(profile_id)
    if platform is not None:
        clauses.append("accounts.platform = ?")
        params.append(platform)
    if enabled is not None:
        clauses.append("accounts.enabled = ?")
        params.append(int(enabled))
    if account_group is not None:
        # Match the literal group (case-sensitive) so empty groups can be
        # filtered out with `account_group=""` while leaving ungrouped rows
        # (stored as the empty string) easy to find when desired.
        clauses.append("accounts.account_group = ?")
        params.append(account_group)
    if search is not None:
        needle = search.strip().lower()
        if needle:
            like = f"%{needle}%"
            clauses.append("(LOWER(accounts.nickname) LIKE ? OR LOWER(accounts.account_name) LIKE ?)")
            params.extend([like, like])
    if workspace_id is not None:
        # ``accounts`` and ``profiles`` both carry ``workspace_id`` (the JOIN
        # adds profiles.workspace_id as a column). Disambiguate to the
        # tenancy column that actually scopes account reads.
        clauses.append("accounts.workspace_id = ?")
        params.append(workspace_id)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY profiles.name, accounts.platform, accounts.account_name"
    with _connect(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
    return [_row_to_account(row) for row in rows]


def list_account_profiles(
    *,
    workspace_id: str | None = None,
    db_path: Path = DB_PATH,
) -> list[dict]:
    """Distinct profile IDs that actually own at least one account.

    Returns ``[{"id": int, "name": str, "slug": str, "count": int}]`` so the
    Accounts tab can show a per-profile filter with a real platform/account
    count. Profiles that don't own any account are omitted — they're not
    useful as an Account filter bucket.

    When ``workspace_id`` is provided, the count is filtered to accounts in
    that workspace — this keeps the count consistent with what the UI sees
    from ``/api/accounts``. Profiles with zero matching accounts are dropped
    for the same reason (we don't want ghost profiles in the filter).
    """
    query = (
        "SELECT profiles.id AS id, profiles.name AS name, profiles.slug AS slug, "
        "COUNT(accounts.id) AS count "
        "FROM profiles LEFT JOIN accounts ON accounts.profile_id = profiles.id"
    )
    params: list[object] = []
    clauses: list[str] = []
    if workspace_id is not None:
        clauses.append("(accounts.workspace_id IS NULL OR accounts.workspace_id = ?)")
        params.append(workspace_id)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " GROUP BY profiles.id, profiles.name, profiles.slug HAVING COUNT(accounts.id) > 0 ORDER BY profiles.name"
    with _connect(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
    return [
        {"id": row["id"], "name": row["name"], "slug": row["slug"], "count": row["count"]}
        for row in rows
    ]


def list_account_groups(
    *,
    workspace_id: str | None = None,
    db_path: Path = DB_PATH,
) -> list[str]:
    """Distinct, non-empty ``account_group`` values for the workspace.

    Used by the Accounts tab UI to populate the group filter dropdown.
    Empty strings are skipped (treated as "ungrouped") so they never appear
    as an actionable bucket."""
    query = "SELECT DISTINCT account_group FROM accounts WHERE account_group != ''"
    params: list[object] = []
    if workspace_id is not None:
        query += " AND workspace_id = ?"
        params.append(workspace_id)
    query += " ORDER BY account_group"
    with _connect(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
    return [row[0] for row in rows]


def update_account_status(
    account_id: int, status: int, *, workspace_id: str | None = None, db_path: Path = DB_PATH
) -> None:
    if workspace_id is not None:
        get_account(account_id, workspace_id=workspace_id, db_path=db_path)
    now = datetime.now(tz=timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    with _connect(db_path) as conn:
        conn.execute(
            "UPDATE accounts SET status = ?, last_checked_at = ? WHERE id = ?",
            (status, now, account_id),
        )
        conn.commit()


def update_account(
    account_id: int,
    *,
    profile_id: int | None = None,
    account_name: str | None = None,
    cookie_path: str | Path | None = None,
    auth_type: str | None = None,
    config: dict | None = None,
    config_patch: dict | None = None,
    enabled: bool | None = None,
    status: int | None = None,
    nickname: str | None = None,
    account_group: str | None = None,
    workspace_id: str | None = None,
    db_path: Path = DB_PATH,
) -> Account:
    """Update an account. When ``workspace_id`` is given, an account owned by
    another workspace raises ``LookupError`` and is left untouched."""
    if config is not None and config_patch is not None:
        raise ValueError('Pass config or config_patch, not both')
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None or (workspace_id is not None and row["workspace_id"] != workspace_id):
            raise LookupError(f"Account not found: id={account_id}")
        current = _row_to_account(row)
        next_profile_id = current.profile_id if profile_id is None else profile_id
        if workspace_id is not None and profile_id is not None:
            parent = conn.execute('SELECT workspace_id FROM profiles WHERE id = ?', (profile_id,)).fetchone()
            if parent is None or parent['workspace_id'] != workspace_id:
                raise LookupError(f'Profile not found: id={profile_id}')
        next_account_name = current.account_name if account_name is None else account_name.strip()
        next_auth_type = current.auth_type if auth_type is None else auth_type
        next_cookie_path = current.cookie_path
        if cookie_path is not None:
            next_cookie_path = str(Path(cookie_path))
        elif not next_cookie_path and (next_auth_type == "cookie" or platform_requires_cookie(current.platform)):
            profile_row = conn.execute("SELECT * FROM profiles WHERE id = ?", (next_profile_id,)).fetchone()
            if profile_row is None:
                raise LookupError(f"Profile not found: id={next_profile_id}")
            next_cookie_path = str(resolve_cookie_path(current.platform, profile_row["slug"], next_account_name))

        # A metadata-only update must not write a previously read config back
        # over a token rotated by another process. Read defaults under the same
        # write transaction, and omit config_json entirely when config=None.
        assignments = ["profile_id = ?", "account_name = ?", "cookie_path = ?", "auth_type = ?",
                       "enabled = ?", "status = ?", "nickname = ?", "account_group = ?"]
        values = [next_profile_id, next_account_name, next_cookie_path, next_auth_type,
                  int(current.enabled if enabled is None else enabled),
                  current.status if status is None else status,
                  current.nickname if nickname is None else nickname.strip(),
                  current.account_group if account_group is None else account_group.strip()]
        if config_patch is not None:
            from myUtils import token_state
            config = dict(current.config or {})
            config.update(config_patch)
            changed = {key for key in config_patch if key in token_state.CREDENTIAL_KEYS
                       and config_patch[key] != (current.config or {}).get(key)}
            if changed:
                # Manual input is configuration, NOT a successful live check.
                config['_credentialRevision'] = token_state._count((current.config or {}).get('_credentialRevision')) + 1
                config['_nativeCredentialState'] = 'unknown'
                config.pop('_nativeCredentialCheckedAt', None)
                config.pop('_lastTokenSelfCheckAt', None)
                if 'accessToken' in changed or 'accessTokenEnv' in changed:
                    config.update(accessTokenExpiryMode='unknown', accessTokenExpiresAtEpoch=None,
                                  accessTokenExpiresAt=config_patch.get('accessTokenExpiresAt', ''),
                                  dataAccessExpiresAt='', dataAccessExpiresAtEpoch=None)
                if 'metaUserAccessToken' in changed:
                    config.update(metaTokenExpiryMode='unknown', metaTokenExpiresAtEpoch=None,
                                  metaUserAccessTokenExpiresAt=config_patch.get('metaUserAccessTokenExpiresAt', ''),
                                  metaUserDataAccessExpiresAt='', metaUserDataAccessExpiresAtEpoch=None)
        if config is not None:
            assignments.append("config_json = ?")
            values.append(json.dumps(config_crypto.encrypt_config_secrets(config), ensure_ascii=False))
        conn.execute(f"UPDATE accounts SET {', '.join(assignments)} WHERE id = ?", (*values, account_id))
        conn.commit()
    return get_account(account_id, workspace_id=workspace_id, db_path=db_path)


def delete_account(account_id: int, *, workspace_id: str | None = None, db_path: Path = DB_PATH) -> None:
    """Delete an account. When ``workspace_id`` is given, an account owned by
    another workspace raises ``LookupError`` and is left intact."""
    if workspace_id is not None:
        get_account(account_id, workspace_id=workspace_id, db_path=db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _block_deleted_account_targets(conn, [f"account:{account_id}"])
        conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        conn.commit()


def ensure_account(
    profile_id: int,
    platform: str,
    account_name: str,
    *,
    db_path: Path = DB_PATH,
) -> Account:
    """Get-or-create an account; the cookie path is determined deterministically."""

    existing = find_account(profile_id, platform, account_name, db_path=db_path)
    if existing is not None:
        return existing
    return add_account(profile_id, platform, account_name, db_path=db_path)


def iter_accounts_for_publish(
    profile_id: int, platform: str, account_names: Iterable[str] | None = None,
    *, db_path: Path = DB_PATH,
) -> list[Account]:
    """Resolve a publish target list to concrete Account rows.

    If ``account_names`` is None, every account on this platform under the
    profile is returned.
    """

    if account_names is None:
        return list_accounts(profile_id=profile_id, platform=platform, db_path=db_path)
    accounts = []
    for name in account_names:
        match = find_account(profile_id, platform, name, db_path=db_path)
        if match is None:
            raise LookupError(
                f"Account '{name}' on platform '{platform}' is not registered "
                f"under profile id={profile_id}"
            )
        accounts.append(match)
    return accounts


def _block_deleted_account_targets(conn, refs: list[str]) -> None:
    """Called in the deletion transaction; never leave runnable dangling refs."""
    from myUtils import jobs
    if not refs:
        return
    placeholders = ",".join("?" for _ in refs)
    unresolved = conn.execute(
        f"SELECT id FROM publish_job_targets WHERE account_ref IN ({placeholders}) "
        "AND status IN ('running','awaiting_delivery','needs_review') LIMIT 1", refs).fetchone()
    if unresolved:
        raise ValueError("Resolve or cancel active/uncertain deliveries before deleting this account")
    affected = conn.execute(
        f"SELECT DISTINCT job_id FROM publish_job_targets WHERE account_ref IN ({placeholders}) "
        "AND status IN ('pending','retrying','blocked')", refs).fetchall()
    conn.execute(
        f"UPDATE publish_job_targets SET status='blocked', error_category='account_missing', "
        "last_error='Destination account was deleted; select an explicit replacement', "
        "lease_owner=NULL,lease_token=NULL,lease_expires_at=NULL,next_attempt_at=NULL "
        f"WHERE account_ref IN ({placeholders}) AND status IN ('pending','retrying','blocked')", refs)
    for row in affected:
        jobs._recount_job(conn, row[0])
