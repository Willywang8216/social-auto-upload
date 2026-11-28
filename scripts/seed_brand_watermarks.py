#!/usr/bin/env python3
"""Seed structured brand watermark configs.

The brand line ("nakedwill.com · @model_will", ...) already exists, buried in
``profiles.settings_json``. This script turns it into ``watermark_configs``
rows that ``myUtils.watermark_service`` can actually read, so the brand
watermark is structured rather than free-form settings.

What it writes -- per profile, per audience language, per media kind:

    brand-<brand>-<language>-video   text watermark, dynamic position
    brand-<brand>-<language>-image   text watermark, randomized corner

Profiles with a single language (Teaching) get ``brand-teaching-video`` /
``brand-teaching-image`` without the language segment. Rows are matched on
``(profile_id, name)``: a second run updates only the fields that differ and
proposes nothing, so the script is safe to re-run.

The script never sets ``profiles.watermark_config_id`` -- adopting a config
switches live rendering for that profile, which is the operator's decision.
Every run prints the exact ``UPDATE`` statements that would adopt the configs.

Dry-run by default; ``--apply`` writes. Exit codes:
  0 = applied / would apply
  2 = nothing to do (all configs already current)
  1 = error

Watermark texts and where they come from (``accounts.config_json`` was read
read-only on 2026-11-29 to confirm the handles):

  * NW     en      ``nakedwill.com · @model_will``
           zh-Hant ``nakedwill.com · @nudeweiwei``
           (twitter twitterUserName=model_will / nudeweiwei, bluesky
           handle=nakedwill.bsky.social / nudeweiwei.bsky.social -- both
           confirmed the specified handles.)
  * SW     en      ``sexualwill.com · @sexualwill``
           (bluesky handle=sexualwill.bsky.social confirmed @sexualwill; the
           twitter account's twitterUserName is ``will_sexual``. The specified
           handle matches a real account, so it is kept; see the report.)
           zh-Hant ``sexualwill.com · @nakedhappylife``
           (twitter twitterUserName=nakedhappylife and bluesky
           handle=nakedhappylife.bsky.social. The originally specified
           ``@guangtimewill`` matches no account in the database and is stale,
           so the discovered handle is seeded instead.)
  * Teaching        ``iamwillywang.com``
           (the specified text carries no handle, so there is nothing to
           discover/confirm.)
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterator, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from myUtils import watermark_service  # noqa: E402  (path set up above)

CONFIG_PREFIX = "brand"

MEDIA_VIDEO = "video"
MEDIA_IMAGE = "image"
MEDIA_KINDS = (MEDIA_VIDEO, MEDIA_IMAGE)

ACTION_INSERT = "insert"
ACTION_UPDATE = "update"
ACTION_UNCHANGED = "unchanged"


@dataclass(frozen=True)
class BrandSpec:
    """A profile whose brand identity should become structured watermarks."""

    profile_name: str
    domain: str
    #: (audience language, watermark text); ``""`` means language-neutral.
    texts: tuple[tuple[str, str], ...]


# The seeded texts. Keep in sync with the docstring's provenance notes.
BRAND_SPECS: tuple[BrandSpec, ...] = (
    BrandSpec(
        profile_name="NW",
        domain="nakedwill.com",
        texts=(
            ("en", "nakedwill.com · @model_will"),
            ("zh-Hant", "nakedwill.com · @nudeweiwei"),
        ),
    ),
    BrandSpec(
        profile_name="SW",
        domain="sexualwill.com",
        texts=(
            ("en", "sexualwill.com · @sexualwill"),
            ("zh-Hant", "sexualwill.com · @nakedhappylife"),
        ),
    ),
    BrandSpec(
        profile_name="Teaching",
        domain="iamwillywang.com",
        texts=(("", "iamwillywang.com"),),
    ),
)


@dataclass(frozen=True)
class PlannedWatermark:
    """One desired ``watermark_configs`` row and what applying it would do."""

    profile_id: int
    profile_name: str
    profile_slug: str
    workspace_id: str | None
    config_name: str
    language: str
    media: str
    text: str
    watermark_type: str
    randomize_position: bool
    video_dynamic_position: bool
    allowed_positions: tuple[str, ...]
    existing_id: int | None
    existing: dict | None
    action: str

    @property
    def desired(self) -> dict:
        """Fields the script owns; anything else on the row is left alone."""
        return {
            "name": self.config_name,
            "watermark_type": self.watermark_type,
            "text": self.text,
            "randomize_position": self.randomize_position,
            "video_dynamic_position": self.video_dynamic_position,
            "allowed_positions": list(self.allowed_positions),
        }

    def changed_fields(self) -> tuple[str, ...]:
        if self.existing is None:
            return tuple(self.desired)
        changes: list[str] = []
        for key, wanted in self.desired.items():
            current = self.existing.get(key)
            if key == "allowed_positions":
                current = _decode_positions(current)
                wanted = list(self.allowed_positions)
            elif key in ("randomize_position", "video_dynamic_position"):
                current = bool(current)
            else:
                current = "" if current is None else str(current)
            if current != wanted:
                changes.append(key)
        return tuple(changes)


@dataclass(frozen=True)
class SeedPlan:
    database: Path
    entries: tuple[PlannedWatermark, ...]
    missing_profiles: tuple[str, ...] = ()
    duplicate_keys: tuple[str, ...] = ()

    @property
    def changes(self) -> tuple[PlannedWatermark, ...]:
        return tuple(e for e in self.entries if e.action != ACTION_UNCHANGED)

    @property
    def has_changes(self) -> bool:
        return bool(self.changes)


# --------------------------- helpers ---------------------------


def _decode_positions(raw: object) -> list[str]:
    if isinstance(raw, list):
        return [str(item) for item in raw]
    try:
        decoded = json.loads(str(raw or "[]"))
    except (TypeError, ValueError):
        return []
    if not isinstance(decoded, list):
        return []
    return [str(item) for item in decoded]


@contextmanager
def _connect(db_path: Path, *, readonly: bool) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    if readonly:
        # Planning must never mutate; query_only turns an accidental write into
        # an error instead of a silent database change.
        conn.execute("PRAGMA query_only = ON")
    try:
        yield conn
    finally:
        conn.close()


def _brand_key(profile_name: str) -> str:
    key = re.sub(r"[^a-z0-9]+", "-", profile_name.strip().lower()).strip("-")
    return key or "profile"


def _config_name(brand_key: str, language: str, media: str) -> str:
    lang = re.sub(r"[^a-z0-9]+", "-", language.strip().lower()).strip("-")
    if lang:
        return f"{CONFIG_PREFIX}-{brand_key}-{lang}-{media}"
    return f"{CONFIG_PREFIX}-{brand_key}-{media}"


# --------------------------- planning ---------------------------


def build_plan(
    db_path: Path | str,
    brands: Sequence[BrandSpec] = BRAND_SPECS,
) -> SeedPlan:
    """Read the database and describe every config that should exist.

    Read-only: opens the database with ``PRAGMA query_only = ON`` and never
    calls the watermark service's write functions.
    """
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"database not found: {path}")
    positions = tuple(watermark_service.POSITIONS)
    entries: list[PlannedWatermark] = []
    missing: list[str] = []
    duplicates: list[str] = []

    with _connect(path, readonly=True) as conn:
        placeholders = ",".join("?" for _ in brands)
        rows = conn.execute(
            "SELECT id, name, slug, workspace_id FROM profiles "
            f"WHERE name IN ({placeholders}) ORDER BY id",
            [brand.profile_name for brand in brands],
        ).fetchall()
        profiles_by_name = {row["name"]: row for row in rows}

        for spec in brands:
            profile = profiles_by_name.get(spec.profile_name)
            if profile is None:
                missing.append(spec.profile_name)
                continue
            profile_id = int(profile["id"])
            workspace_id = profile["workspace_id"]
            brand_key = _brand_key(spec.profile_name)
            for language, text in spec.texts:
                for media in MEDIA_KINDS:
                    name = _config_name(brand_key, language, media)
                    existing_rows = conn.execute(
                        "SELECT * FROM watermark_configs "
                        "WHERE profile_id = ? AND name = ? ORDER BY id LIMIT 2",
                        (profile_id, name),
                    ).fetchall()
                    if len(existing_rows) > 1:
                        duplicates.append(f"profile_id={profile_id} name={name!r}")
                    existing = dict(existing_rows[0]) if existing_rows else None
                    entry = PlannedWatermark(
                        profile_id=profile_id,
                        profile_name=profile["name"],
                        profile_slug=profile["slug"],
                        workspace_id=None if workspace_id is None else str(workspace_id),
                        config_name=name,
                        language=language,
                        media=media,
                        text=text,
                        watermark_type=watermark_service.WATERMARK_TYPE_TEXT,
                        randomize_position=media == MEDIA_IMAGE,
                        video_dynamic_position=media == MEDIA_VIDEO,
                        allowed_positions=positions,
                        existing_id=None if existing is None else int(existing["id"]),
                        existing=existing,
                        action=ACTION_UNCHANGED,
                    )
                    if existing is None:
                        action = ACTION_INSERT
                    elif entry.changed_fields():
                        action = ACTION_UPDATE
                    else:
                        action = ACTION_UNCHANGED
                    entries.append(replace(entry, action=action))

    return SeedPlan(
        database=path,
        entries=tuple(entries),
        missing_profiles=tuple(missing),
        duplicate_keys=tuple(duplicates),
    )


def apply_plan(plan: SeedPlan) -> list[PlannedWatermark]:
    """Write the planned rows through ``watermark_service``.

    Only rows whose action is ``insert`` or ``update`` are touched; unchanged
    rows are not rewritten, which keeps a second run a true no-op.
    """
    applied: list[PlannedWatermark] = []
    for entry in plan.changes:
        if entry.action == ACTION_INSERT:
            watermark_service.create_watermark_config(
                profile_id=entry.profile_id,
                name=entry.config_name,
                watermark_type=entry.watermark_type,
                text=entry.text,
                randomize_position=entry.randomize_position,
                video_dynamic_position=entry.video_dynamic_position,
                allowed_positions=list(entry.allowed_positions),
                workspace_id=entry.workspace_id,
                db_path=plan.database,
            )
        else:
            watermark_service.update_watermark_config(
                int(entry.existing_id),
                watermark_type=entry.watermark_type,
                text=entry.text,
                randomize_position=entry.randomize_position,
                video_dynamic_position=entry.video_dynamic_position,
                allowed_positions=list(entry.allowed_positions),
                db_path=plan.database,
            )
        applied.append(entry)
    return applied


# --------------------------- reporting ---------------------------


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def format_plan(plan: SeedPlan, *, limit: int = 40) -> list[str]:
    """Render a bounded, human-readable plan (no side effects)."""
    lines = [
        f"database: {plan.database}",
        f"configs planned: {len(plan.entries)} "
        f"({len(plan.changes)} pending, {len(plan.entries) - len(plan.changes)} up-to-date)",
    ]
    if plan.missing_profiles:
        lines.append("profiles not found (skipped): " + ", ".join(plan.missing_profiles))
    if plan.duplicate_keys:
        lines.append(
            "duplicate (profile_id, name) rows; the lowest id is used: "
            + "; ".join(plan.duplicate_keys)
        )
    lines.append(
        f"{'ACTION':<10} {'PROFILE':<10} {'CONFIG':<24} {'MEDIA':<6} TEXT"
    )
    for entry in plan.entries[: max(limit, 0)]:
        text = entry.text if len(entry.text) <= 44 else entry.text[:41] + "..."
        lines.append(
            f"{entry.action:<10} {entry.profile_name:<10} "
            f"{entry.config_name:<24} {entry.media:<6} {text}"
        )
    if len(plan.entries) > limit:
        lines.append(
            f"... {len(plan.entries) - limit} more row(s) not shown "
            f"(limit {limit}; total {len(plan.entries)})"
        )
    return lines


def adoption_sql(plan: SeedPlan, *, limit: int = 40) -> list[str]:
    """Exact SQL the operator runs to adopt a config for a profile."""
    lines = [
        "-- Adopting a config flips live rendering for that profile; this",
        "-- script never sets profiles.watermark_config_id itself.",
    ]
    for entry in plan.entries[: max(limit, 0)]:
        lines.append(
            "UPDATE profiles SET watermark_config_id = "
            "(SELECT id FROM watermark_configs "
            f"WHERE profile_id = {entry.profile_id} "
            f"AND name = {_sql_literal(entry.config_name)}) "
            f"WHERE id = {entry.profile_id} AND name = {_sql_literal(entry.profile_name)};"
        )
    if plan.entries:
        lines.append(
            "-- rollback: UPDATE profiles SET watermark_config_id = NULL WHERE id IN ("
            + ", ".join(str(pid) for pid in sorted({e.profile_id for e in plan.entries}))
            + ");"
        )
    return lines


# --------------------------- CLI ---------------------------


class _ArgumentParser(argparse.ArgumentParser):
    """Usage errors exit 1 so they cannot be mistaken for "nothing to do"."""

    def error(self, message: str):  # type: ignore[override]
        self.print_usage(sys.stderr)
        raise SystemExit(1)


def build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        description="Seed brand watermark configs (dry-run unless --apply).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the configs (default: dry-run, nothing is written)",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="SQLite database (default: the watermark service's DB_PATH)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=40,
        help="max rows printed per table (default 40)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    db_path = Path(args.db_path) if args.db_path else Path(watermark_service.DB_PATH)
    limit = max(1, int(args.limit))
    try:
        plan = build_plan(db_path)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for line in format_plan(plan, limit=limit):
        print(line)

    if not args.apply:
        print()
        for line in adoption_sql(plan, limit=limit):
            print(line)
        print()
        print("dry-run: nothing written (pass --apply to write)")
        return 0 if plan.has_changes else 2

    if not plan.has_changes:
        print("nothing to do")
        return 2
    try:
        applied = apply_plan(plan)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"error while applying: {exc}", file=sys.stderr)
        return 1
    print(f"\napplied {len(applied)} config(s)")
    try:
        remaining = build_plan(db_path).changes
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"error while verifying: {exc}", file=sys.stderr)
        return 1
    if remaining:
        print(
            f"error: {len(remaining)} config(s) still differ after apply: "
            + ", ".join(entry.config_name for entry in remaining),
            file=sys.stderr,
        )
        return 1
    for line in adoption_sql(plan, limit=limit):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
