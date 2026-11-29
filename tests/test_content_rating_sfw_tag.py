"""The pipeline's own derivative names must not hide the operator's SFW tag.

Evidence for this file: ``…纪录片…__sfw-watermarked_video_part8of19_pub.mp4``
— a maths/English tutorial — was rated NSFW because ``__sfw`` sits to the left
of decorations the pipeline appends itself (``-watermarked_video_part8of19_pub``)
and :func:`rating_for_filename` only looked at the stem's edges. It was then
refused by Instagram/Facebook and re-routed to an adult channel.

The operator's rule stays exactly as stated: a name is SFW only when the token
``sfw`` starts or ends the stem. These tests only assert that the pipeline's
decorations are removed before that rule is applied — an unlabelled name is
still NSFW.
"""
import pytest

from myUtils.content_rating import RATING_NSFW, RATING_SFW, rating_for_filename


@pytest.mark.parametrize("name", [
    # The real name from the incident: __sfw tag, then prep decorations, then _pub.
    "…纪录片聪明生活经济学 看完最大的感受是很多人一辈__sfw-watermarked_video_part8of19_pub.mp4",
    "…纪录片…__sfw-watermarked_video_part1of19_pub.mp4",
    "Forest 48__sfw-watermarked_image.jpg",
    "clip_sfw_watermarked_video_part2of19_pub.mp4",
    "clip_sfw-watermarked_video.mp4",
    "SFW morning walk.mp4",
    "sfw_clip.mp4",
    # A Telegram re-encode of an SFW file stays SFW.
    "…纪录片…__sfw-watermarked_video_part8of19_pub_tg_pub.mp4",
])
def test_pipeline_decorations_do_not_hide_the_sfw_tag(name):
    assert rating_for_filename(name) == RATING_SFW


@pytest.mark.parametrize("name", [
    # Unlabelled is NSFW — the operator's default, unchanged.
    "Forest Nude Elegance 58__nsfw-watermarked_image.jpg",
    "Graffiti Walls and Raw Defiance 23.jpg",
    "20261024095109313.mp4",
    "20d9394f-4def-4b27-82df-7887fa734e86_SFW_NWSW_sfw_pub.mp4",
    # Both tags present: contradictory, so the strict reading wins.
    "clip__sfw__nsfw-watermarked_video.mp4",
    "clip__nsfw-watermarked_video_part3of9_pub.mp4",
])
def test_unlabelled_and_contradictory_names_stay_nsfw(name):
    assert rating_for_filename(name) == RATING_NSFW
