"""Meta cannot fetch percent-encoded non-ASCII media URLs; serve an ASCII alias.

A 138 s episode part failed as container ERROR/UNKNOWN while the identical bytes
under ``ep1-part2-sfw.mp4`` reached FINISHED, so ``served_url`` must never put a
percent-encoded non-ASCII basename on the wire.
"""
from __future__ import annotations

import os

from myUtils import video_artifacts


def _serve(tmp_path, monkeypatch, name: str):
    root = tmp_path / "generated"
    root.mkdir(exist_ok=True)
    src = root / name
    src.write_bytes(b"video-bytes")
    monkeypatch.setattr(video_artifacts, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(video_artifacts.ops_alerts, "public_app_origin", lambda: "https://example.test")
    return src, video_artifacts.served_url(src)


def test_ascii_basename_is_served_unchanged(tmp_path, monkeypatch):
    _src, url = _serve(tmp_path, monkeypatch, "ep1-part2-sfw.mp4")
    assert url == "https://example.test/getFile?filename=ep1-part2-sfw.mp4"


def test_non_ascii_basename_is_served_through_an_ascii_alias(tmp_path, monkeypatch):
    src, url = _serve(tmp_path, monkeypatch, "\u5f71\u7247 \u2013 \u7b2c2\u6bb5.mp4")
    assert url is not None
    assert url.isascii() and "%" not in url, url
    served_name = url.rsplit("filename=", 1)[1]
    served = tmp_path / "generated" / served_name
    assert served.is_file()
    assert os.path.samefile(served, src), "the alias must be the same bytes, not a re-encode"


def test_alias_is_stable_across_calls(tmp_path, monkeypatch):
    _src, first = _serve(tmp_path, monkeypatch, "\u865f\u7a31.mp4")
    _src2, second = _serve(tmp_path, monkeypatch, "\u865f\u7a31.mp4")
    assert first == second
