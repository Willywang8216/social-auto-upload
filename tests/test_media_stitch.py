"""Stitching a warning asset must not let it dictate the post's geometry."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from myUtils import media_pipeline as M

SOURCE_INFO = {
    "streams": [
        {"codec_type": "video", "width": 1080, "height": 1906, "r_frame_rate": "30/1", "pix_fmt": "yuv420p"},
        {"codec_type": "audio", "sample_rate": "48000", "channels": 2},
    ]
}
SILENT_INFO = {
    "streams": [
        {"codec_type": "video", "width": 2574, "height": 3218, "r_frame_rate": "30/1", "pix_fmt": "yuv420p"},
    ]
}


class FakeRunner:
    """Records commands and answers ffprobe from a filename -> payload map."""

    def __init__(self, infos=None):
        self.infos = infos or {}
        self.commands: list[list[str]] = []

    def __call__(self, command, **_kwargs):
        self.commands.append(list(command))
        if Path(command[0]).name.endswith("ffprobe"):
            info = self.infos.get(Path(command[-1]).name, SOURCE_INFO)
            return SimpleNamespace(stdout=json.dumps(info), returncode=0)
        return SimpleNamespace(stdout="", returncode=0)

    def ffmpeg_commands(self):
        return [c for c in self.commands if Path(c[0]).name.endswith("ffmpeg")]


@pytest.fixture()
def files(tmp_path):
    source = tmp_path / "post.mp4"
    warning = tmp_path / "warning.mp4"
    still = tmp_path / "warning.png"
    for path in (source, warning, still):
        path.write_bytes(b"stub")
    return source, warning, still


def test_single_part_is_copied_without_touching_ffmpeg(tmp_path, files):
    source, _warning, _still = files
    runner = FakeRunner()
    out = tmp_path / "out.mp4"

    M.stitch_videos(source, out, runner=runner)

    assert out.exists()
    assert runner.commands == []


def test_reference_geometry_is_imposed_on_every_part(tmp_path, files):
    source, warning, _still = files
    runner = FakeRunner({"warning.mp4": SILENT_INFO})

    M.stitch_videos(source, tmp_path / "out.mp4", lead=[warning], runner=runner)

    encodes = [c for c in runner.ffmpeg_commands() if "-vf" in c]
    assert len(encodes) == 2
    for command in encodes:
        scale = command[command.index("-vf") + 1]
        assert "scale=1080:1906" in scale
        assert "setsar=1" in scale


def test_a_silent_warning_gets_a_silent_track(tmp_path, files):
    """Without this the concat filter had no audio pad to link and refused."""
    source, warning, _still = files
    runner = FakeRunner({"warning.mp4": SILENT_INFO})

    M.stitch_videos(source, tmp_path / "out.mp4", lead=[warning], runner=runner)

    warning_encode = next(c for c in runner.ffmpeg_commands() if str(warning) in c)
    assert "anullsrc" in " ".join(warning_encode)


def test_a_still_is_given_a_duration(tmp_path, files):
    source, _warning, still = files
    runner = FakeRunner({"warning.png": SILENT_INFO})

    M.stitch_videos(source, tmp_path / "out.mp4", lead=[still], runner=runner)

    still_encode = next(c for c in runner.ffmpeg_commands() if str(still) in c)
    assert "-loop" in still_encode and "1" in still_encode
    assert "-t" in still_encode


def test_the_final_pass_stream_copies_the_normalised_parts(tmp_path, files):
    source, warning, still = files
    runner = FakeRunner({"warning.mp4": SILENT_INFO, "warning.png": SILENT_INFO})

    M.stitch_videos(source, tmp_path / "out.mp4", lead=[still, warning], runner=runner)

    concat = runner.ffmpeg_commands()[-1]
    assert concat[concat.index("-f") + 1] == "concat"
    assert "-c" in concat and concat[concat.index("-c") + 1] == "copy"


def test_a_reference_without_geometry_is_refused(tmp_path, files):
    source, _warning, _still = files
    runner = FakeRunner({"post.mp4": {"streams": []}})

    with pytest.raises(ValueError):
        M.stitch_videos(source, tmp_path / "out.mp4", lead=[source], runner=runner)


def test_probe_reads_fps_and_audio(tmp_path, files):
    source, warning, _still = files
    runner = FakeRunner({"post.mp4": SOURCE_INFO, "warning.mp4": SILENT_INFO})

    loud = M.probe_video_stream(source, runner=runner)
    silent = M.probe_video_stream(warning, runner=runner)

    assert (loud["width"], loud["height"], loud["fps"]) == (1080, 1906, 30.0)
    assert loud["has_audio"] is True and loud["channels"] == 2
    assert silent["has_audio"] is False
    assert (silent["width"], silent["height"]) == (2574, 3218)
