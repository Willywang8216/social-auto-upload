"""``media_prep.shrink`` must be able to re-encode on codec grounds alone.

Evidence: a Telegram target was blocked with "Video needs preprocessing for
telegram: H.264/yuv420p, H.264 High profile". The file was already
1080x1920/30fps and small, so ``shrink`` copied it byte-for-byte and the copy
failed the same check. ``force=True`` is the escape hatch; without it the
existing platform-agnostic behaviour is unchanged.
"""
import types
from pathlib import Path

from myUtils import media_prep


def _patch(monkeypatch, calls):
    monkeypatch.setattr(media_prep, "probe", lambda path: {
        "width": 1080, "height": 1920, "fps": 30.0, "has_audio": True})
    monkeypatch.setattr(media_prep, "should_shrink", lambda meta, **kwargs: False)
    monkeypatch.setattr(media_prep, "_ensure_tool", lambda tool: str(tool))

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        Path(cmd[-1]).write_bytes(b"encoded")
        return types.SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(media_prep, "_run", fake_run)


def test_force_reencodes_even_when_size_and_dimensions_are_fine(tmp_path, monkeypatch):
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"original")
    calls = []
    _patch(monkeypatch, calls)

    out = media_prep.shrink(src, tmp_path / "forced", platforms={"telegram"}, force=True)

    assert calls, "force=True must reach ffmpeg instead of copying"
    assert out.read_bytes() == b"encoded"
    assert "yuv420p" in calls[0], "the publishing profile must still set the pixel format"


def test_without_force_a_platform_agnostic_copy_is_used(tmp_path, monkeypatch):
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"original")
    calls = []
    _patch(monkeypatch, calls)

    out = media_prep.shrink(src, tmp_path / "plain", platforms={"telegram"})

    assert not calls, "no encode should happen when the container facts already fit"
    assert out.read_bytes() == b"original"
