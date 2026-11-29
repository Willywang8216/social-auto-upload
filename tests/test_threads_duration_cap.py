"""Threads rejects long video with an opaque container ERROR; cap at the measured ceiling."""
from myUtils import platform_limits


def test_threads_video_cap_is_the_measured_ceiling():
    # 2026-11-29: 276 s reached container ERROR, 240 s and 200 s reached FINISHED
    # with identical media and copy, so 300 s (the advertised figure) must not ship.
    assert platform_limits.video_max_seconds("threads") == 240.0


def test_recorded_cap_matches_the_publisher_constant():
    from myUtils import prepared_publishers
    assert prepared_publishers.THREADS_MAX_VIDEO_SECONDS == 240.0


def test_the_276s_derivative_is_now_refused_before_upload(monkeypatch, tmp_path):
    from myUtils import media_pipeline, prepared_publishers
    sample = tmp_path / "secondhalf.mp4"
    sample.write_bytes(b"not really a video")
    monkeypatch.setattr(media_pipeline, "probe_video_duration", lambda _path: 276.4)
    try:
        prepared_publishers._enforce_video_limits(str(sample), "threads")
    except prepared_publishers.PreparedPublishError as exc:
        assert "exceeds the 240s limit" in str(exc)
        assert exc.retryable is False
    else:
        raise AssertionError("a 276 s Threads video must be refused before upload")


def test_a_240s_part_is_still_accepted(monkeypatch, tmp_path):
    from myUtils import media_pipeline, prepared_publishers
    sample = tmp_path / "part.mp4"
    sample.write_bytes(b"not really a video")
    monkeypatch.setattr(media_pipeline, "probe_video_duration", lambda _path: 240.0)
    prepared_publishers._enforce_video_limits(str(sample), "threads")
