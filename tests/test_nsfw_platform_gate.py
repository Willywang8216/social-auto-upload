"""NSFW must never be claimed for a platform that forbids nudity."""
from myUtils import jobs


def _payload(*paths, **extra):
    payload = {"artifacts": [{"local_path": p} for p in paths]}
    payload.update(extra)
    return payload


def test_a_filename_without_the_sfw_tag_rates_nsfw():
    assert jobs._payload_rating(_payload("/x/episode__nsfw-video.mp4")) == "nsfw"


def test_an_explicit_sfw_label_cannot_override_conflicting_media():
    payload = _payload("/x/episode__nsfw-video.mp4", contentRating="sfw")
    assert jobs._payload_rating(payload) == 'nsfw'
    assert jobs._payload_rating(_payload('/x/unknown.mp4', contentRating='sfw')) == 'nsfw'
    assert jobs._payload_rating(_payload('/x/sfw_morning.mp4', contentRating='sfw', sfwFlag='nsfw')) == 'nsfw'
    assert jobs._payload_rating({'artifacts': [None]}) == 'nsfw'
    assert jobs._nsfw_platform_blocked('facebook', 'unlabelled')


def test_an_explicit_nsfw_label_overrides_a_clean_filename():
    payload = _payload("/x/sfw_morning.mp4", contentRating="nsfw")
    assert jobs._payload_rating(payload) == "nsfw"


def test_an_sfw_filename_at_the_edge_rates_sfw():
    assert jobs._payload_rating(_payload("/x/sfw_morning.mp4")) == "sfw"


def test_a_payload_without_media_is_unlabelled():
    assert jobs._payload_rating({"artifacts": []}) == "unlabelled"


def test_nsfw_is_blocked_on_the_five_restricted_platforms():
    for platform in ("instagram", "facebook", "threads", "youtube", "tiktok"):
        assert jobs._nsfw_platform_blocked(platform, "nsfw") is True
    for platform in ("twitter", "telegram", "bluesky", "nw_sw_blog"):
        assert jobs._nsfw_platform_blocked(platform, "nsfw") is False


def test_sfw_is_never_blocked():
    for platform in ("instagram", "facebook", "threads", "youtube", "tiktok"):
        assert jobs._nsfw_platform_blocked(platform, "sfw") is False
