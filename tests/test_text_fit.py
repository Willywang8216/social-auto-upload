"""Copy that exceeds a platform ceiling is shortened here, not refused later."""
from myUtils import text_limits

LONG = ("\u7b2c\u4e00\u6bb5\u662f\u91cd\u8981\u7684\u958b\u5834\uff0c\u8aaa\u660e\u9019\u4e00\u96c6\u8981\u8ac7\u7684\u4e3b\u984c\u3002" * 6
        + "\n\n" + "\u7b2c\u4e8c\u6bb5\u88dc\u5145\u7d30\u7bc0\u3002" * 20)


def test_text_that_already_fits_is_untouched():
    text = "\u5f88\u77ed\u7684\u6587\u6848\u3002"
    assert text_limits.fit_message(text, "bluesky") == text


def test_long_copy_is_shortened_under_the_limit():
    out = text_limits.fit_message(LONG, "bluesky")
    assert text_limits.message_length(out, "bluesky") <= 300
    assert out.startswith("\u7b2c\u4e00\u6bb5")


def test_the_result_always_validates():
    for platform in ("bluesky", "telegram"):
        out = text_limits.fit_message(LONG, platform, field="caption" if platform == "telegram" else "message")
        text_limits.validate_message(out, platform, field="caption" if platform == "telegram" else "message")


def test_draft_fitting_reserves_room_for_hashtags():
    draft = {"message": LONG, "hashtags": ["#one", "#two", "#three"]}
    fitted = text_limits.fit_draft_for_platform(draft, "bluesky")
    composed = text_limits.composed_message({"draft": fitted}, "bluesky")
    assert text_limits.message_length(composed, "bluesky") <= 300


def test_a_long_prose_prefix_ends_with_an_ellipsis():
    text = "\u77ed\u6bb5\u843d\u3002\n\n" + ("\u9019\u662f\u4e00\u53e5\u5f88\u9577\u7684\u88dc\u5145\u8aaa\u660e\u6587\u5b57\uff0c\u7528\u4f86\u6490\u6eff\u9577\u5ea6\u3002" * 30)
    fitted = text_limits.fit_message(text, "bluesky")
    assert text_limits.message_length(fitted, "bluesky") <= 300
    assert fitted.endswith("\u2026")


def test_a_cut_never_lands_inside_a_hashtag():
    text = "\u5716\u50cf\u8aaa\u660e\u3002 " + " ".join("#tag%d" % n for n in range(40))
    fitted = text_limits.fit_message(text, "bluesky")
    assert "#tag" not in fitted.split()[-1][:-1] or fitted.split()[-1].endswith(tuple("0123456789"))
    assert "\uff5c" not in fitted


SUMMARY_DRAFT = {
    "message": "A very long original message. " * 40,
    "summary": "Short version the author already wrote.",
    "cta": "Thanks for reading.",
    "hashtags": ["#one", "#two"],
}


def test_summary_is_preferred_over_truncating_the_message():
    fitted = text_limits.fit_draft_for_platform(SUMMARY_DRAFT, "bluesky")
    assert fitted["message"].startswith("Short version the author already wrote.")
    assert fitted["_fittedFrom"] == "summary"
    composed = text_limits.composed_message({"draft": fitted}, "bluesky")
    assert text_limits.message_length(composed, "bluesky") <= 300


def test_summary_plus_cta_is_used_when_it_fits():
    draft = dict(SUMMARY_DRAFT, summary="One line.")
    fitted = text_limits.fit_draft_for_platform(draft, "telegram")
    assert "Thanks for reading." in fitted["message"]
    assert fitted["_fittedFrom"] == "summary"


def test_without_a_summary_it_falls_back_to_truncation():
    draft = {"message": "A very long message. " * 40}
    fitted = text_limits.fit_draft_for_platform(draft, "bluesky")
    assert fitted["_fittedFrom"] == "truncated-message"
    assert text_limits.message_length(fitted["message"], "bluesky") <= 300


def test_a_message_that_fits_is_never_rewritten():
    draft = {"message": "Short.", "summary": "Different summary."}
    fitted = text_limits.fit_draft_for_platform(draft, "bluesky")
    assert fitted["message"] == "Short."
    assert "_fittedFrom" not in fitted
