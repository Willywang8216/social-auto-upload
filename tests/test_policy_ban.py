"""The ban rule: NSFW must be refused on every restricted platform, always."""
from sau.core import policy

RESTRICTED = sorted(policy.RESTRICTED_PLATFORMS)
ADULT_SAFE = ["twitter", "telegram", "bluesky", "nw_sw_blog"]


def test_unlabelled_and_empty_are_nsfw():
    assert policy.rating([]) == policy.NSFW
    assert policy.rating([""]) == policy.NSFW
    assert policy.rating(["episode.mp4"]) == policy.NSFW


def test_sfw_requires_every_file_to_be_tagged():
    assert policy.rating(["sfw_a.mp4"]) == policy.SFW
    assert policy.rating(["sfw_a.mp4", "sfw_b.mp4"]) == policy.SFW
    assert policy.rating(["sfw_a.mp4", "episode.mp4"]) == policy.NSFW
    assert policy.rating(["sfw_a.mp4", "b__nsfw.mp4"]) == policy.NSFW


def test_pipeline_decorations_do_not_hide_the_tag():
    assert policy.rating(["clip__sfw-watermarked_video_part3of7_pub.mp4"]) == policy.SFW
    assert policy.rating(["clip__nsfw_pub_tg.mp4"]) == policy.NSFW


def test_nsfw_is_refused_on_every_restricted_platform():
    for platform in RESTRICTED:
        for name in ("episode.mp4", "clip__nsfw.mp4", ""):
            assert policy.may_send(policy.rating([name]), platform) is False, (platform, name)
        assert policy.may_send("nsfw", platform) is False
        assert policy.may_send("unlabelled", platform) is False


def test_only_explicit_sfw_reaches_a_restricted_platform():
    for platform in RESTRICTED:
        assert policy.may_send(policy.rating(["sfw_clip.mp4"]), platform) is True


def test_nsfw_still_reaches_adult_platforms():
    for platform in ADULT_SAFE:
        assert policy.may_send(policy.rating(["clip__nsfw.mp4"]), platform) is True


def test_platform_matching_is_case_and_space_insensitive():
    assert policy.may_send("nsfw", "  Instagram ") is False
    assert policy.may_send("sfw", "INSTAGRAM") is True


def test_language_must_match_the_declared_audience():
    assert policy.language_matches("zh-Hant", "zh-Hant") is True
    assert policy.language_matches("zh-Hant", "en") is False
    assert policy.language_matches("en", None) is True


def test_a_multi_valued_audience_accepts_each_tag():
    assert policy.language_matches("en", "en,zh-Hant") is True
    assert policy.language_matches("zh-Hant", "en, zh-Hant") is True
    assert policy.language_matches("ja", "en,zh-Hant") is False


def test_missing_content_language_is_never_admitted_to_a_declared_audience():
    assert policy.language_matches(None, "zh-Hant") is False
    assert policy.language_matches("", "en") is False


def test_copy_limits_are_enforced_where_known():
    assert policy.copy_fits("threads", "x" * 500) is True
    assert policy.copy_fits("threads", "x" * 501) is False
    assert policy.copy_fits("unknown_platform", "x" * 10000) is True


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("policy tests ok")

def test_nsfw_anywhere_in_the_name_wins():
    assert policy.rating(["sfw.nsfw.mp4"]) == policy.NSFW
    assert policy.rating(["sfw_nsfwclip.mp4"]) == policy.NSFW
    assert policy.rating(["clip__nsfw_pub.mp4"]) == policy.NSFW
    assert policy.rating(["sfw_clip_nsfw_pub.mp4"]) == policy.NSFW


def test_an_unknown_platform_is_treated_as_restricted():
    for platform in ("ig", "fb", "youtube_shorts", "instagram_reels", "meta", ""):
        assert policy.may_send(policy.rating(["clip__nsfw.mp4"]), platform) is False
        assert policy.may_send(policy.rating(["sfw_clip.mp4"]), platform) is True


def test_the_adult_allowlist_is_explicit():
    assert policy.UNRESTRICTED_PLATFORMS == {"telegram", "bluesky", "twitter", "nw_sw_blog"}
    assert policy.RESTRICTED_PLATFORMS.isdisjoint(policy.UNRESTRICTED_PLATFORMS)

def test_a_bare_zh_matches_traditional_chinese_audiences():
    assert policy.language_matches("zh", "zh-Hant") is True
    assert policy.language_matches("zh-TW", "zh-Hant") is True
    assert policy.language_matches("zh", "en,zh-Hant") is True
    assert policy.language_matches("zh-Hans", "zh-Hant") is False
    assert policy.language_matches("en", "zh-Hant") is False
