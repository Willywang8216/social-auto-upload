"""Two hygiene rules that were silently blocking publishable work.

1. Generated copy has to fit the ceiling it is *actually* published under.
   Generation ran before the post's media was known, so Telegram copy was
   written against the 4096-character message limit and then rejected at
   admission as a 1024-character caption - which refuses to shorten approved
   copy. Six targets sat blocked with messages like
   ``telegram caption is 1958 characters; limit is 1024``.

2. A video that is small enough still has to be technically conformant.
   ``should_shrink`` only looked at size, dimensions and frame rate, so a file
   with non-square pixels or a Main profile skipped the encode pass entirely and
   then failed admission: ``Video needs preprocessing for telegram:
   H.264/yuv420p, H.264 High profile, square pixels``.
"""

from __future__ import annotations

import unittest

from myUtils import media_prep, text_limits


def _conformant_meta(**overrides) -> dict:
    """Metadata that already satisfies the publishing profile."""
    meta = {
        "duration": 30.0,
        "size": 8 * 1024 * 1024,
        "width": 1080,
        "height": 1920,
        "fps": 30.0,
        "codec": "h264",
        "pix_fmt": "yuv420p",
        "profile": "High",
        "field_order": "progressive",
        "sample_aspect_ratio": "1:1",
        "rotation": 0,
        "has_audio": True,
        "audio_codec": "aac",
        "audio_profile": "LC",
        "audio_bit_rate": 128_000,
        "audio_channels": 2,
        "audio_sample_rate": 48_000,
    }
    meta.update(overrides)
    return meta


class GeneratedCopyCeilingTests(unittest.TestCase):
    def test_telegram_ceiling_is_the_caption_limit(self) -> None:
        # 4096 is the text-message limit; 1024 is what a media caption gets.
        self.assertEqual(text_limits.strictest_message_limit("telegram"), 1024)

    def test_over_long_telegram_copy_is_fitted(self) -> None:
        fitted = text_limits.fit_generated_message("字" * 1958, "telegram")
        self.assertLessEqual(
            text_limits.message_length(fitted, "telegram", field="caption"), 1024
        )

    def test_over_long_bluesky_copy_is_fitted(self) -> None:
        fitted = text_limits.fit_generated_message("x" * 377, "bluesky")
        self.assertLessEqual(text_limits.message_length(fitted, "bluesky"), 300)

    def test_copy_inside_the_ceiling_is_untouched(self) -> None:
        text = "A short post that already fits."
        self.assertEqual(text_limits.fit_generated_message(text, "telegram"), text)
        self.assertEqual(text_limits.fit_generated_message(text, "bluesky"), text)

    def test_blank_copy_is_not_rewritten(self) -> None:
        # Empty-copy detection is validate_post's job; fitting must not invent
        # or delete text.
        self.assertEqual(text_limits.fit_generated_message("", "telegram"), "")
        self.assertEqual(text_limits.fit_generated_message("   ", "telegram"), "   ")

class MediaNormalisationTests(unittest.TestCase):
    def test_conformant_video_needs_nothing(self) -> None:
        self.assertFalse(media_prep.needs_normalisation(_conformant_meta()))

    def test_non_square_pixels_need_normalisation(self) -> None:
        self.assertTrue(
            media_prep.needs_normalisation(_conformant_meta(sample_aspect_ratio="4:3"))
        )

    def test_missing_sar_is_treated_as_square(self) -> None:
        self.assertFalse(
            media_prep.needs_normalisation(_conformant_meta(sample_aspect_ratio=""))
        )

    def test_non_conformant_codec_and_pixel_format(self) -> None:
        self.assertTrue(media_prep.needs_normalisation(_conformant_meta(codec="hevc")))
        self.assertTrue(media_prep.needs_normalisation(_conformant_meta(pix_fmt="yuv444p")))

    def test_non_high_profile_needs_normalisation(self) -> None:
        self.assertTrue(media_prep.needs_normalisation(_conformant_meta(profile="Main")))

    def test_interlaced_and_rotated_need_normalisation(self) -> None:
        self.assertTrue(media_prep.needs_normalisation(_conformant_meta(field_order="tt")))
        self.assertTrue(media_prep.needs_normalisation(_conformant_meta(rotation=90)))

    def test_audio_problems_need_normalisation(self) -> None:
        cases = {
            "audio_codec": "opus",
            "audio_profile": "HE-AAC",
            "audio_bit_rate": 256_000,
            "audio_channels": 6,
            "audio_sample_rate": 96_000,
        }
        for field, value in cases.items():
            with self.subTest(field=field):
                self.assertTrue(
                    media_prep.needs_normalisation(_conformant_meta(**{field: value}))
                )

    def test_no_audio_ignores_audio_fields(self) -> None:
        meta = _conformant_meta(has_audio=False, audio_codec="", audio_bit_rate=0)
        self.assertFalse(media_prep.needs_normalisation(meta))


class ShouldShrinkTriggerTests(unittest.TestCase):
    def test_small_but_non_conformant_file_takes_the_encode_pass(self) -> None:
        # The actual defect: 8 MB, 1080x1920, 30 fps looked "fine", so the pass
        # was skipped and admission failed instead.
        meta = _conformant_meta(sample_aspect_ratio="4:3", profile="Main")
        self.assertTrue(media_prep.should_shrink(meta, threshold_mb=300))

    def test_small_conformant_file_skips_the_encode_pass(self) -> None:
        self.assertFalse(media_prep.should_shrink(_conformant_meta(), threshold_mb=300))

    def test_size_still_triggers(self) -> None:
        meta = _conformant_meta(size=400 * 1024 * 1024)
        self.assertTrue(media_prep.should_shrink(meta, threshold_mb=300))


if __name__ == "__main__":
    unittest.main()
