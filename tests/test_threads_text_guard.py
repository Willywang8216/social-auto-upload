"""Threads rejects a contact block; the guard drops exactly those lines."""
from myUtils.prepared_publishers import _threads_publishable_text

BODY = "\u300a\u9023\u7d50\u7684\u89e3\u5256\u300b\u7b2c\u4e00\u96c6\uff1a\u67cf\u62c9\u5716\u5f0f\u95dc\u4fc2\u7684\u96e3\u984c\u3002"
CTA = "\u8b1d\u8b1d\u4f60\u548c\u6211\u4e00\u8d77\u8d70\u9019\u6bb5\u65c5\u7a0b\uff0c\u6b61\u8fce\u5230 https://sexualwill.com \u770b\u66f4\u591a\u3002"
LABELS = "\u7db2\u7ad9\uff1ahttps://sexualwill.com\uff5c\u806f\u7d61\uff1ahttps://contacts.sexualwill.com"
WITH_EMAIL = LABELS + "\uff5cEmail\uff1awill@sexualwill.com"


def test_contact_block_with_email_is_dropped_and_prose_kept():
    payload = {}
    text = "\n\n".join([BODY, CTA, WITH_EMAIL, "\u4f60\u89ba\u5f97\u754c\u7dda\u6e05\u695a\u55ce\uff1f"])
    sent = _threads_publishable_text(text, payload=payload)
    assert sent == "\n\n".join([BODY, CTA, "\u4f60\u89ba\u5f97\u754c\u7dda\u6e05\u695a\u55ce\uff1f"])
    assert payload["_threadsTextTrim"]["original"] == text
    assert payload["_threadsTextTrim"]["dropped_lines"] == [WITH_EMAIL]


def test_label_only_url_line_is_dropped_without_leaving_debris():
    payload = {}
    text = "\n\n".join([BODY, CTA, LABELS])
    sent = _threads_publishable_text(text, payload=payload)
    assert sent == "\n\n".join([BODY, CTA])
    assert "\uff5c" not in sent
    assert "\u7db2\u7ad9\uff1a" not in sent


def test_links_inside_a_real_sentence_are_untouched():
    payload = {}
    tail = ("\u9019\u4e00\u6bb5\u662f\u771f\u6b63\u7684\u53e5\u5b50\uff0c\u8aaa\u660e\u70ba\u4ec0\u9ebc\u754c\u7dda\u503c\u5f97"
            "\u8ac7\u6e05\u695a\uff0c\u4e5f\u9644\u4e0a\u4e09\u500b\u53c3\u8003\u9023\u7d50\uff1ahttps://a.example"
            "\u3001https://b.example \u8207 https://c.example\uff0c\u6b61\u8fce\u6162\u6162\u770b\u3002")
    text = "\n\n".join([BODY, CTA, tail])
    assert _threads_publishable_text(text, payload=payload) == text
    assert payload == {}


def test_short_label_line_with_three_links_is_treated_as_a_contact_block():
    payload = {}
    labels = (LABELS + "\uff5c\u5f71\u7247\uff1ahttps://video.sexualwill.com")
    text = "\n\n".join([BODY, CTA, labels])
    sent = _threads_publishable_text(text, payload=payload)
    assert sent == "\n\n".join([BODY, CTA])
    assert payload["_threadsTextTrim"]["dropped_lines"] == [labels]


def test_text_without_contact_block_is_returned_unchanged():
    payload = {}
    text = "\n\n".join([BODY, CTA])
    assert _threads_publishable_text(text, payload=payload) == text
    assert payload == {}


def test_message_that_is_only_a_contact_block_is_never_emptied():
    payload = {}
    assert _threads_publishable_text(WITH_EMAIL, payload=payload) == WITH_EMAIL
    assert payload == {}


def test_trim_is_logged_with_hashes_for_the_audit_trail():
    """The guard must log the trim, whatever else the session did to logging.

    This used ``caplog``, which only sees records that reach the root logger. In
    a full-suite run the record stopped arriving and the assertion failed on an
    empty capture, while the same test passed on its own - a property of the
    session's logging state, not of the guard. Attaching the handler to the
    emitting logger makes the assertion about the guard again.
    """
    import logging
    from myUtils import prepared_publishers as pp

    captured: list[str] = []

    class _Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record.getMessage())

    handler = _Grab(level=logging.WARNING)
    target = logging.getLogger(pp.__name__)
    previous_level = target.level
    previous_disabled = target.disabled
    # Logger.disabled is checked before any handler, so a logger disabled by an
    # earlier test (fileConfig) emits nothing at all - the empty capture this
    # assertion used to see. Clear it and restore it like the level.
    target.disabled = False
    target.addHandler(handler)
    target.setLevel(logging.WARNING)
    try:
        payload = {}
        text = "\n\n".join([BODY, CTA, WITH_EMAIL])
        pp._threads_publishable_text(text, payload=payload)
    finally:
        target.removeHandler(handler)
        target.setLevel(previous_level)
        target.disabled = previous_disabled

    messages = " ".join(captured)
    assert "threads text guard: dropped 1 contact line" in messages
