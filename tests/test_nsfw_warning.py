"""The warning card follows the media's rating, never the profile's."""

from __future__ import annotations

import pytest

from myUtils import campaign_media_prep as C
from myUtils import media_compliance

ASSET = "/assets/warning.png"


def _resolve(_id):
    return ASSET


def test_sfw_media_gets_no_warning():
    """NW and SW both publish SFW posts; they must not be stamped."""

    lead = C._nsfw_warning_lead(
        {"nsfwWarning": 7}, "/m/post_sfw.mp4", {}, resolve=_resolve
    )

    assert lead == []


def test_nsfw_media_gets_the_warning():
    lead = C._nsfw_warning_lead(
        {"nsfwWarning": 7}, "/m/post.mp4", {}, resolve=_resolve
    )

    assert lead == [ASSET]


def test_unconfigured_profile_gets_no_warning():
    assert C._nsfw_warning_lead({}, "/m/post.mp4", {}, resolve=_resolve) == []


def test_images_are_left_alone():
    """A video warning card has no meaning in front of a still."""

    lead = C._nsfw_warning_lead(
        {"nsfwWarning": 7}, "/m/post.png", {}, resolve=_resolve
    )

    assert lead == []


def test_an_sfw_flag_cannot_hide_nsfw_media():
    """The filename is the rule; the flag may only make things stricter."""

    lead = C._nsfw_warning_lead(
        {"nsfwWarning": 7}, "/m/post.mp4", {"sfwFlag": "sfw"}, resolve=_resolve
    )

    assert lead == [ASSET]


def test_an_unrestorable_asset_refuses_rather_than_publishing_bare():
    with pytest.raises(media_compliance.MediaPreparationError):
        C._nsfw_warning_lead(
            {"nsfwWarning": 7}, "/m/post.mp4", {}, resolve=lambda _id: None
        )


def test_the_configured_id_is_passed_through():
    seen = {}

    def resolve(record_id):
        seen["id"] = record_id
        return ASSET

    C._nsfw_warning_lead({"nsfwWarning": "42"}, "/m/post.mp4", {}, resolve=resolve)

    assert seen["id"] == 42
