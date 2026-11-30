"""A raw original must not be mistaken for a prepared, watermarked variant.

Target 8038 (TikTok) was refused with "TikTok requires the unwatermarked source
variant" although its artifact **was** the unwatermarked original ??159,272,370
bytes, sha ``8044bc74?圳`, ``artifact_kind: raw_remote_upload`` ??while the
watermarked re-encode of the same video exists separately (90,321,241 bytes).

The gate fired because ``_is_prepared()`` counts a bare ``sha256`` as
"prepared", and every registered artifact carries a digest. The third clause then
demanded ``unwatermarked: True`` from a source that never claimed to be prepared.

The guard that matters: anything that declares a watermark ??in its kind *or*
its path ??or that a preparation policy produced without the unwatermarked
marker, is still refused.
"""
from myUtils import publish_media_guard as g

SHA = "8044bc74" + "0" * 56


def test_raw_source_carrying_only_a_digest_is_not_prepared():
    assert g._prepared_by_policy({"sha256": SHA}) is False


def test_policy_produced_bytes_count_as_prepared():
    assert g._prepared_by_policy({"preparation_policy_version": "2026-11-05-v3"}) is True


def test_watermark_is_detected_in_the_kind():
    assert g._declares_watermark({"artifact_kind": "watermarked_video"}) is True


def test_watermark_is_detected_in_the_path_too():
    assert g._declares_watermark(
        {"local_path": "/x/y__sfw-watermarked_video_part1of3_pub.mp4"}) is True


def test_the_genuine_unwatermarked_original_is_not_a_watermark_claim():
    assert g._declares_watermark({
        "artifact_kind": "raw_remote_upload",
        "local_path": "/app/videoFile/7am summer nature park__sfw.mp4",
    }) is False

