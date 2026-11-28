"""profiles: make the per-variant brand identity first-class

A profile has always been one row per brand, so the facts that actually
distinguish the public identities -- which variant a row serves ("nsfw" vs
"sfw"), the link-in-bio entries, the brand domain, and the exact text burned
into media -- only existed as free-form keys inside ``profiles.settings_json``.
That made them invisible to SQL, impossible to validate, and impossible to seed
(the watermark seeder had nothing structured to read; see
``scripts/seed_brand_watermarks.py``). This revision gives each of them a
column:

* ``variant``: ``'nsfw'``, ``'sfw'`` or NULL. NULL is deliberate -- splitting a
  brand into per-variant rows is an operator data decision, not a migration.
* ``bio_links_json``: JSON array of link-in-bio entries, NOT NULL DEFAULT '[]'.
* ``brand_domain``: canonical brand domain, NOT NULL DEFAULT ''.
* ``watermark_text``: exact watermark line, NOT NULL DEFAULT ''.

The backfill maps the existing NW / SW / Teaching profiles by ``name`` to their
domains. It only fills a column while it is still empty, so a re-run (or a
later operator edit) never clobbers a value, and ``variant`` stays NULL for
every row. ``op.batch_alter_table`` keeps the statements SQLite-friendly: the
new columns have literal server defaults, so they are added with a plain
``ALTER TABLE ... ADD COLUMN`` (no table copy), while the downgrade's
column drops use the batch copy-and-rebuild path SQLite requires.

Revision ID: 0029_profile_brand_fields
Revises: 0028_teaching_repurpose
Create Date: 2026-11-29
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0029_profile_brand_fields"
down_revision = "0028_teaching_repurpose"
branch_labels = None
depends_on = None

# (profiles.name, brand domain). Matched case-sensitively on ``name`` because
# that is how the operator labels these rows in the Accounts/Profiles UI.
_BRANDS = (
    ("NW", "nakedwill.com"),
    ("SW", "sexualwill.com"),
    ("Teaching", "iamwillywang.com"),
)

# Idempotent per column: a column that already has a value keeps it, so this
# can run after a partial manual backfill (or after the operator overrides a
# domain) without destroying the edit.
_BACKFILL_SQL = """
UPDATE profiles
   SET brand_domain = CASE
           WHEN COALESCE(brand_domain, '') = '' THEN :domain
           ELSE brand_domain
       END,
       watermark_text = CASE
           WHEN COALESCE(watermark_text, '') = '' THEN :domain
           ELSE watermark_text
       END
 WHERE name = :name
   AND (COALESCE(brand_domain, '') = '' OR COALESCE(watermark_text, '') = '')
"""

# Column order matches the order they are listed in the docstring and in
# myUtils.profiles.Profile. Kept in a factory so each upgrade() call builds
# fresh Column objects (Alembic attaches them to a Table internally).
_DROP_ORDER = ("variant", "bio_links_json", "brand_domain", "watermark_text")


def _new_columns() -> tuple[sa.Column, ...]:
    return (
        sa.Column("variant", sa.Text(), nullable=True),
        sa.Column(
            "bio_links_json", sa.Text(), nullable=False, server_default="[]"
        ),
        sa.Column("brand_domain", sa.Text(), nullable=False, server_default=""),
        sa.Column("watermark_text", sa.Text(), nullable=False, server_default=""),
    )


def backfill_statements() -> tuple[tuple[str, dict[str, str]], ...]:
    """Return the backfill as ``(sql, params)`` pairs.

    A pure function so tests can execute the exact statements the migration
    runs without booting an Alembic migration context.
    """
    return tuple(
        (_BACKFILL_SQL, {"domain": domain, "name": name})
        for name, domain in _BRANDS
    )


def _column_names() -> set[str]:
    bind = op.get_bind()
    return {column["name"] for column in sa.inspect(bind).get_columns("profiles")}


def upgrade() -> None:
    existing = _column_names()
    pending = [column for column in _new_columns() if column.name not in existing]
    if pending:
        with op.batch_alter_table("profiles") as batch_op:
            for column in pending:
                batch_op.add_column(column)

    bind = op.get_bind()
    for statement, params in backfill_statements():
        bind.execute(sa.text(statement), params)


def downgrade() -> None:
    existing = _column_names()
    removable = [name for name in _DROP_ORDER if name in existing]
    if not removable:
        return
    with op.batch_alter_table("profiles") as batch_op:
        for name in removable:
            batch_op.drop_column(name)
