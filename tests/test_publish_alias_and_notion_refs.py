"""Three false negatives that blocked real publishes on 2026-11-30.

Evidence:

* Target 8157 ??two artifact rows describe one image. The first records its
  digest under ``metadata``, the second at the top level. The alias guard
  compared ``"0568ab42..."`` against ``None`` and refused with "Media aliases
  refer to different approved bytes" although the bytes were identical.
* Targets 8041/10670/10901 ??prepared artifacts carried a ``/repo/...`` prefix
  from a prep run whose ``BASE_DIR`` was ``/repo``. ``/repo`` was not a known
  mount, so no relative form was derived, no ``file_records`` row matched, and
  the worker raised ``PrerequisiteUnavailable("identity")`` while the bytes sat
  on Drive.
* Target 10809 (and every queued ``notion:`` target) ??``file_ref`` was
  ``notion:<page-id>`` and got resolved as a media path, i.e. as
  ``/app/videoFile/notion:<page-id>``, so a text-only blog post always blocked.
"""
import types
from pathlib import Path

import pytest

from myUtils import prepared_publishers, worker

SHA = "0568ab42876fa79485869e26d08d93c2b85364cefdbb78a1b0b3036ae7e89548"


# --- the digest may live in metadata or at the top level --------------------


def test_digest_is_read_wherever_it_is_recorded():
    assert prepared_publishers._approved_sha({"metadata": {"sha256": SHA}}) == SHA
    assert prepared_publishers._approved_sha({"sha256": SHA}) == SHA
    assert prepared_publishers._approved_sha({"metadata": {"checksum": SHA.upper()}}) == SHA


def test_absent_digest_is_not_a_digest():
    assert prepared_publishers._approved_sha({}) == ""
    assert prepared_publishers._approved_sha({"metadata": {}}) == ""
    assert prepared_publishers._approved_sha({"metadata": {"sha256": None}}) == ""


# --- alias merging: unknown is not proof of difference ----------------------


def _stub_alias_inputs(monkeypatch):
    from myUtils import publish_admission, publish_media_guard

    monkeypatch.setattr(publish_admission, "_validate_approved_aliases",
                        lambda payload, artifacts: None)
    monkeypatch.setattr(publish_admission, "approved_alt_text", lambda payload, artifact: "")
    monkeypatch.setattr(publish_media_guard, "is_context_artifact", lambda a: False)
    monkeypatch.setattr(publish_media_guard, "is_support_artifact", lambda a: False)
    monkeypatch.setattr(publish_media_guard, "media_kind", lambda a: "image")


def test_alias_with_one_unknown_digest_merges(monkeypatch):
    """The 8157 case: identical bytes, digest recorded on only one row."""
    _stub_alias_inputs(monkeypatch)
    payload = {"artifacts": [
        {"local_path": "generated/a.jpg", "metadata": {"sha256": SHA}},
        {"local_path": "generated/a.jpg", "sha256": SHA,
         "public_url": "https://example.test/generated/a.jpg"},
    ]}
    media = prepared_publishers._extract_media(payload)
    assert len(media["images"]) == 1
    assert media["images"][0]["public_url"] == "https://example.test/generated/a.jpg"


def test_alias_with_two_known_different_digests_still_conflicts(monkeypatch):
    """The guard must keep its teeth: two *known* digests that differ is a real fault."""
    _stub_alias_inputs(monkeypatch)
    payload = {"artifacts": [
        {"local_path": "generated/a.jpg", "metadata": {"sha256": SHA}},
        {"local_path": "generated/a.jpg", "sha256": "f" * 64,
         "public_url": "https://example.test/generated/a.jpg"},
    ]}
    with pytest.raises(prepared_publishers.PreparedPublishError):
        prepared_publishers._extract_media(payload)


# --- a /repo prefix is a real mount, not an unknown absolute path -----------


def test_repo_prefix_resolves_onto_the_running_base_dir():
    relative = "generated/publish-preprocessing/2026-11-07-v4/abc/plan0-part1of1-encode0.mp4"
    resolved = worker._resolve_media_path("/repo/" + relative)
    assert Path(resolved) == Path(worker.BASE_DIR) / relative


# --- a notion: ref is a page, never a file ----------------------------------


def test_notion_ref_is_not_resolved_as_media(monkeypatch):
    seen = []
    monkeypatch.setattr(worker, "_ensure_artifact_paths_local",
                        lambda payload, *, db_path: seen.append(payload))
    payload = {"artifacts": []}
    target = types.SimpleNamespace(file_ref="notion:403fcdc6-586f-8126-aa8d-cc2112b267a3")
    worker._materialise_publish_media(payload, target, db_path=Path("/nonexistent/db.sqlite"))
    assert payload["artifacts"] == []
    assert seen == [payload]


def test_plain_file_ref_is_still_resolved_as_media(monkeypatch):
    """Control: the fix must not turn ordinary media references into text posts."""
    monkeypatch.setattr(worker, "_ensure_artifact_paths_local",
                        lambda payload, *, db_path: None)
    payload = {"artifacts": []}
    target = types.SimpleNamespace(file_ref="videoFile/_batch1/clip.mp4")
    with pytest.raises(Exception):
        worker._materialise_publish_media(payload, target, db_path=Path("/nonexistent/db.sqlite"))

