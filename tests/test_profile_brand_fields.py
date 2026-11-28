"""Tests for the profiles brand columns, migration 0029 and the watermark seeder.

Everything runs against a throwaway SQLite file built from the production
schema shape; no test reads or writes ``db/database.db``.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from myUtils import profiles as profile_registry  # noqa: E402

REVISION_PATH = REPO_ROOT / "migrations" / "versions" / "0029_profile_brand_fields.py"
SEEDER_PATH = REPO_ROOT / "scripts" / "seed_brand_watermarks.py"

# The columns added by migration 0029, as declared there. The test schema below
# must keep them so the mapper exercises the same shape the migration creates.
_PROFILES_DDL = """
CREATE TABLE profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    description TEXT DEFAULT '',
    settings_json TEXT NOT NULL DEFAULT '{}',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    default_language TEXT DEFAULT 'en',
    timezone TEXT DEFAULT 'UTC',
    system_prompt TEXT DEFAULT '',
    writing_style_prompt TEXT DEFAULT '',
    contact_details TEXT DEFAULT '',
    default_cta TEXT DEFAULT '',
    default_hashtags TEXT DEFAULT '',
    default_link TEXT DEFAULT '',
    watermark_config_id INTEGER REFERENCES watermark_configs(id) ON DELETE SET NULL,
    google_sheet_folder_id TEXT DEFAULT '',
    workspace_id VARCHAR(36),
    variant TEXT,
    bio_links_json TEXT NOT NULL DEFAULT '[]',
    brand_domain TEXT NOT NULL DEFAULT '',
    watermark_text TEXT NOT NULL DEFAULT ''
)
"""

_WATERMARK_DDL = """
CREATE TABLE watermark_configs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id INTEGER,
    name TEXT NOT NULL DEFAULT 'default',
    watermark_type TEXT NOT NULL DEFAULT 'text',
    text TEXT DEFAULT '',
    image_path TEXT DEFAULT '',
    opacity REAL NOT NULL DEFAULT 0.3,
    scale REAL NOT NULL DEFAULT 0.15,
    margin INTEGER NOT NULL DEFAULT 24,
    randomize_position INTEGER NOT NULL DEFAULT 0,
    video_dynamic_position INTEGER NOT NULL DEFAULT 0,
    video_position_change_min_seconds INTEGER NOT NULL DEFAULT 1,
    video_position_change_max_seconds INTEGER NOT NULL DEFAULT 5,
    allowed_positions TEXT NOT NULL DEFAULT '["top_left","top_right","bottom_left","bottom_right"]',
    font_family TEXT DEFAULT '',
    font_size INTEGER DEFAULT 0,
    font_color TEXT DEFAULT 'white',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    workspace_id VARCHAR(36),
    FOREIGN KEY(profile_id) REFERENCES profiles(id) ON DELETE SET NULL
)
"""


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - import machinery
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


SEEDER = _load_module(SEEDER_PATH, "sau_seed_brand_watermarks")


class TempDatabaseMixin(unittest.TestCase):
    """Builds a fresh SQLite database per test with the production shape."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(_PROFILES_DDL + ";" + _WATERMARK_DDL + ";")
            conn.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def add_profile(self, name: str, slug: str | None = None, **columns: object) -> int:
        fields = {"name": name, "slug": slug or name.lower(), **columns}
        keys = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        with closing(sqlite3.connect(self.db_path)) as conn:
            cursor = conn.execute(
                f"INSERT INTO profiles ({keys}) VALUES ({marks})",
                list(fields.values()),
            )
            conn.commit()
            return int(cursor.lastrowid)


class ProfileBrandFieldTests(TempDatabaseMixin):
    def test_profile_round_trips_brand_fields(self) -> None:
        profile_id = profile_registry.create_profile("Brand", db_path=self.db_path).id

        created = profile_registry.get_profile(profile_id, db_path=self.db_path)
        self.assertEqual(created.bio_links, [])
        self.assertEqual(created.brand_domain, "")
        self.assertEqual(created.watermark_text, "")
        self.assertIsNone(created.variant)

        links = [
            {"label": "Main", "url": "https://nakedwill.com", "language": "en"},
            {"label": "中文", "url": "https://nakedwill.com/zh", "language": "zh-Hant"},
        ]
        updated = profile_registry.update_profile(
            profile_id,
            variant="nsfw",
            bio_links=links,
            brand_domain="nakedwill.com",
            watermark_text="nakedwill.com · @model_will",
            db_path=self.db_path,
        )
        self.assertEqual(updated.variant, "nsfw")
        self.assertEqual(updated.bio_links, links)
        self.assertEqual(updated.brand_domain, "nakedwill.com")
        self.assertEqual(updated.watermark_text, "nakedwill.com · @model_will")

        reread = profile_registry.get_profile(profile_id, db_path=self.db_path)
        self.assertEqual(reread.variant, "nsfw")
        self.assertEqual(reread.bio_links, links)
        self.assertEqual(reread.brand_domain, "nakedwill.com")
        self.assertEqual(reread.watermark_text, "nakedwill.com · @model_will")

        # The list is persisted as JSON text, not as the Python repr.
        with closing(sqlite3.connect(self.db_path)) as conn:
            raw = conn.execute(
                "SELECT bio_links_json FROM profiles WHERE id = ?", (profile_id,)
            ).fetchone()[0]
        self.assertEqual(json.loads(raw), links)

    def test_bio_links_defaults_to_empty_list_and_tolerates_bad_json(self) -> None:
        profile_id = profile_registry.create_profile("Malformed", db_path=self.db_path).id
        self.assertEqual(
            profile_registry.get_profile(profile_id, db_path=self.db_path).bio_links, []
        )

        for bad in ("{not json", "", "null", '{"a": 1}', '"just a string"'):
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.execute(
                    "UPDATE profiles SET bio_links_json = ? WHERE id = ?",
                    (bad, profile_id),
                )
                conn.commit()
            profile = profile_registry.get_profile(profile_id, db_path=self.db_path)
            self.assertEqual(profile.bio_links, [], f"malformed value: {bad!r}")

    def test_update_profile_ignores_unknown_extended_fields(self) -> None:
        profile_id = profile_registry.create_profile("Brand", db_path=self.db_path).id
        updated = profile_registry.update_profile(
            profile_id, not_a_column="ignored", db_path=self.db_path
        )
        self.assertEqual(updated.name, "Brand")


class BrandBackfillTests(TempDatabaseMixin):
    def _revision(self):
        try:
            import alembic  # noqa: F401
        except ModuleNotFoundError:  # pragma: no cover - environment-specific
            self.skipTest("alembic is not installed")
        return _load_module(REVISION_PATH, "sau_revision_0029_profile_brand_fields")

    def test_revision_lineage_matches_the_discovered_head(self) -> None:
        revision = self._revision()
        self.assertEqual(revision.revision, "0029_profile_brand_fields")
        # The head discovered in migrations/versions when this was written.
        self.assertEqual(revision.down_revision, "0028_teaching_repurpose")

    def test_backfill_maps_brands_and_leaves_variant_null(self) -> None:
        revision = self._revision()
        ids = {
            "NW": self.add_profile("NW", "nw"),
            "SW": self.add_profile("SW", "sw"),
            "Teaching": self.add_profile("Teaching", "teaching"),
            "Other": self.add_profile("Money Systems Lab", "money-systems-lab"),
        }
        expected = {
            "NW": ("nakedwill.com", "nakedwill.com"),
            "SW": ("sexualwill.com", "sexualwill.com"),
            "Teaching": ("iamwillywang.com", "iamwillywang.com"),
            "Money Systems Lab": ("", ""),
        }
        with closing(sqlite3.connect(self.db_path)) as conn:
            for statement, params in revision.backfill_statements():
                conn.execute(statement, params)
            conn.commit()
            rows = {
                row[0]: (row[1], row[2], row[3])
                for row in conn.execute(
                    "SELECT name, variant, brand_domain, watermark_text FROM profiles"
                )
            }

        self.assertEqual(set(rows), set(expected))
        for name, (domain, text) in expected.items():
            variant, got_domain, got_text = rows[name]
            self.assertIsNone(variant, f"{name} must stay un-split (variant NULL)")
            self.assertEqual(got_domain, domain, name)
            self.assertEqual(got_text, text, name)
        self.assertEqual(
            [profile_id for profile_id in ids.values() if profile_id is None], []
        )

    def test_backfill_is_idempotent_and_keeps_operator_edits(self) -> None:
        revision = self._revision()
        teaching_id = self.add_profile("Teaching", "teaching")
        nw_id = self.add_profile("NW", "nw")
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "UPDATE profiles SET brand_domain = 'kept.example' WHERE id = ?",
                (teaching_id,),
            )
            conn.commit()

        def run_backfill() -> None:
            with closing(sqlite3.connect(self.db_path)) as conn:
                for statement, params in revision.backfill_statements():
                    conn.execute(statement, params)
                conn.commit()

        run_backfill()
        run_backfill()
        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = {
                row[0]: (row[1], row[2])
                for row in conn.execute(
                    "SELECT id, brand_domain, watermark_text FROM profiles"
                )
            }
        self.assertEqual(rows[teaching_id], ("kept.example", "iamwillywang.com"))
        self.assertEqual(rows[nw_id], ("nakedwill.com", "nakedwill.com"))


class SeedBrandWatermarksTests(TempDatabaseMixin):
    def _seed_profiles(self) -> dict[str, int]:
        return {
            "NW": self.add_profile("NW", "nw"),
            "SW": self.add_profile("SW", "sw"),
            "Teaching": self.add_profile("Teaching", "teaching"),
        }

    def test_plan_is_idempotent(self) -> None:
        ids = self._seed_profiles()

        plan = SEEDER.build_plan(self.db_path)
        self.assertEqual(plan.missing_profiles, ())
        self.assertTrue(plan.has_changes)
        self.assertEqual(len(plan.entries), 10)  # NW/SW 2 languages x 2 media + Teaching 2
        by_name = {entry.config_name: entry for entry in plan.entries}
        self.assertEqual(
            sorted(by_name),
            sorted(
                [
                    "brand-nw-en-video",
                    "brand-nw-en-image",
                    "brand-nw-zh-hant-video",
                    "brand-nw-zh-hant-image",
                    "brand-sw-en-video",
                    "brand-sw-en-image",
                    "brand-sw-zh-hant-video",
                    "brand-sw-zh-hant-image",
                    "brand-teaching-video",
                    "brand-teaching-image",
                ]
            ),
        )
        self.assertEqual(
            by_name["brand-nw-en-video"].text, "nakedwill.com · @model_will"
        )
        self.assertEqual(
            by_name["brand-nw-zh-hant-video"].text, "nakedwill.com · @nudeweiwei"
        )
        self.assertEqual(by_name["brand-sw-en-video"].text, "sexualwill.com · @sexualwill")
        # Discovered from accounts.config_json (twitter/bluesky) because the
        # originally specified @guangtimewill matches no account.
        self.assertEqual(
            by_name["brand-sw-zh-hant-video"].text,
            "sexualwill.com · @nakedhappylife",
        )
        self.assertEqual(by_name["brand-teaching-video"].text, "iamwillywang.com")
        self.assertEqual(by_name["brand-nw-en-video"].profile_id, ids["NW"])
        self.assertTrue(by_name["brand-nw-en-video"].video_dynamic_position)
        self.assertFalse(by_name["brand-nw-en-video"].randomize_position)
        self.assertFalse(by_name["brand-nw-en-image"].video_dynamic_position)
        self.assertTrue(by_name["brand-nw-en-image"].randomize_position)

        SEEDER.apply_plan(plan)

        second = SEEDER.build_plan(self.db_path)
        self.assertFalse(
            second.has_changes,
            f"second plan still proposes: {[e.config_name for e in second.changes]}",
        )
        self.assertEqual(len(second.entries), len(plan.entries))
        self.assertTrue(all(e.action == "unchanged" for e in second.entries))

        # Seeding must not adopt the configs for the operator.
        with closing(sqlite3.connect(self.db_path)) as conn:
            adopted = conn.execute(
                "SELECT COUNT(*) FROM profiles WHERE watermark_config_id IS NOT NULL"
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT COUNT(*) FROM watermark_configs WHERE enabled = 1"
            ).fetchone()[0]
        self.assertEqual(adopted, 0)
        self.assertEqual(rows, len(plan.entries))

    def test_plan_updates_drifted_text_in_place(self) -> None:
        self._seed_profiles()
        SEEDER.apply_plan(SEEDER.build_plan(self.db_path))
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "UPDATE watermark_configs SET text = 'stale' "
                "WHERE name = 'brand-nw-en-video'"
            )
            conn.commit()

        plan = SEEDER.build_plan(self.db_path)
        self.assertEqual(
            [entry.config_name for entry in plan.changes], ["brand-nw-en-video"]
        )
        self.assertEqual(plan.changes[0].changed_fields(), ("text",))
        SEEDER.apply_plan(plan)
        with closing(sqlite3.connect(self.db_path)) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM watermark_configs WHERE name = 'brand-nw-en-video'"
            ).fetchone()[0]
            text = conn.execute(
                "SELECT text FROM watermark_configs WHERE name = 'brand-nw-en-video'"
            ).fetchone()[0]
        self.assertEqual(count, 1, "matching on (profile_id, name) must not duplicate")
        self.assertEqual(text, "nakedwill.com · @model_will")

    def test_cli_dry_run_apply_and_nothing_to_do(self) -> None:
        self.add_profile("NW", "nw")
        output = io.StringIO()

        with redirect_stdout(output):
            self.assertEqual(SEEDER.main(["--db-path", str(self.db_path)]), 0)
        self.assertIn("dry-run: nothing written", output.getvalue())
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM watermark_configs").fetchone()[0], 0)

        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                SEEDER.main(["--db-path", str(self.db_path), "--apply"]), 0
            )
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM watermark_configs").fetchone()[0], 4
            )

        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                SEEDER.main(["--db-path", str(self.db_path), "--apply"]), 2
            )
            self.assertEqual(SEEDER.main(["--db-path", str(self.db_path)]), 2)
    def test_missing_database_is_an_error(self) -> None:
        missing = Path(self._tmp.name) / "nope" / "missing.db"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(SEEDER.main(["--db-path", str(missing)]), 1)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
