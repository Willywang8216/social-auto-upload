"""The text-only carousel branch: prose in, at most ten verbatim cards out.

The correctness rule that matters here is fidelity: every non-title card body has
to be a contiguous substring of the article, because this branch exists precisely
so an article with no video can be published without a second, lossy rewrite.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from myUtils import carousel_cards

PARAGRAPHS = (
    "Teaching is a long conversation about a single idea.",
    "A lesson that survives the week is the one a student can repeat back in their own words.",
    "I rewrote the same explanation four times, and only the fourth version landed.",
    "Students rarely remember the diagram. They remember the sentence that explained why the diagram existed.",
    "Feedback that names the next step beats feedback that scores the last one.",
    "So the note that matters is the one a reader can act on tomorrow morning.",
)
ARTICLE = "\n\n".join(PARAGRAPHS)


def _rendering_available() -> bool:
    """Pillow plus the Traditional-Chinese brand fonts the renderer verifies."""
    try:
        from myUtils.repurpose.brand import default_kit
    except Exception:
        return False
    try:
        default_kit(theme="cream")
    except Exception:
        return False
    return True


#: Proves the import-time contract rather than assuming it: run in a child
#: process where importing PIL is impossible, so a module-level Pillow import
#: fails loudly instead of being masked by an earlier test.
_NO_PILLOW_PROBE = """
import sys
import tempfile


class NoPillow:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'PIL' or fullname.startswith('PIL.'):
            raise ImportError('Pillow is not installed on this host')
        return None


def check(condition, message):
    if not condition:
        raise SystemExit(message)


sys.meta_path.insert(0, NoPillow())
from myUtils import carousel_cards

check('PIL' not in sys.modules, 'Pillow was imported at module import time')
refused = False
with tempfile.TemporaryDirectory() as tmp:
    try:
        carousel_cards.render_carousel(
            [{'role': 'title', 'title': 'A title', 'body': ''}], tmp, brand='no-such-brand'
        )
    except ValueError:
        refused = True
check(refused, 'render_carousel accepted an unknown brand')
check('PIL' not in sys.modules, 'an invalid brand still imported Pillow')
print('no-pillow-ok')
"""


class PlanSlideTests(unittest.TestCase):
    def test_first_slide_titles_the_article_and_last_slide_acts(self) -> None:
        slides = carousel_cards.plan_slides(ARTICLE)
        self.assertLessEqual(len(slides), 8)
        self.assertEqual(slides[0]["role"], "title")
        self.assertEqual(slides[0]["body"], "")
        self.assertEqual(slides[-1]["role"], "action")

    def test_every_body_is_a_verbatim_substring_of_the_article(self) -> None:
        slides = carousel_cards.plan_slides(ARTICLE)
        for index, slide in enumerate(slides[1:], 1):
            with self.subTest(index=index):
                self.assertNotEqual(slide["body"].strip(), "")
                self.assertIn(slide["body"], ARTICLE)

    def test_hard_wrapped_article_keeps_the_substring_invariant(self) -> None:
        article = "First line of the note.\nSecond line of the note.\nThird line of the note."
        slides = carousel_cards.plan_slides(article)
        self.assertGreater(len(slides), 1)
        for index, slide in enumerate(slides[1:], 1):
            with self.subTest(index=index):
                self.assertIn(slide["body"], article)

    def test_middle_roles_cycle_between_explanation_and_example(self) -> None:
        slides = carousel_cards.plan_slides(ARTICLE, max_slides=8)
        self.assertEqual(
            [slide["role"] for slide in slides[1:-1]],
            ["explanation", "example", "explanation", "example"],
        )

    def test_max_slides_is_respected_and_the_last_paragraph_survives(self) -> None:
        for max_slides in (2, 3, 4, 5, 8):
            with self.subTest(max_slides=max_slides):
                slides = carousel_cards.plan_slides(ARTICLE, max_slides=max_slides)
                self.assertLessEqual(len(slides), max_slides)
                self.assertEqual(slides[0]["role"], "title")
                self.assertEqual(slides[-1]["role"], "action")
                self.assertEqual(slides[-1]["body"], PARAGRAPHS[-1])
                self.assertIn(slides[-1]["body"], ARTICLE)

    def test_sampling_keeps_the_first_middle_paragraph(self) -> None:
        slides = carousel_cards.plan_slides(ARTICLE, max_slides=3)
        self.assertEqual(len(slides), 3)
        self.assertEqual(slides[1]["body"], PARAGRAPHS[1])

    def test_single_paragraph_article_does_not_repeat_itself(self) -> None:
        slides = carousel_cards.plan_slides("One idea, said once and well.")
        self.assertEqual([slide["role"] for slide in slides], ["title"])
        self.assertEqual(slides[0]["title"], "One idea, said once and well.")

    def test_empty_and_whitespace_input_yields_no_slides(self) -> None:
        self.assertEqual(carousel_cards.plan_slides(""), [])
        self.assertEqual(carousel_cards.plan_slides("  \n\n\t  "), [])

    def test_title_is_the_first_sentence_and_is_clipped(self) -> None:
        sentence = " ".join(["An opening sentence that is deliberately long"] * 6) + "."
        slides = carousel_cards.plan_slides(f"{sentence}\n\nA second paragraph follows.")
        self.assertLessEqual(len(slides[0]["title"]), carousel_cards.TITLE_LIMIT + 1)
        self.assertTrue(slides[0]["title"].endswith("…"))
        self.assertEqual(carousel_cards.plan_slides(ARTICLE)[0]["title"], PARAGRAPHS[0])

    def test_invalid_arguments_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            carousel_cards.plan_slides(None)
        with self.assertRaises(ValueError):
            carousel_cards.plan_slides(ARTICLE, max_slides=0)
        with self.assertRaises(ValueError):
            carousel_cards.plan_slides(ARTICLE, max_slides=True)


class InstagramCarouselTests(unittest.TestCase):
    def test_ten_cards_pass_through_in_order(self) -> None:
        paths = [Path(f"card-{index:02d}.jpg") for index in range(10)]
        self.assertEqual(carousel_cards.instagram_carousel(paths), paths)

    def test_eleven_cards_are_refused_with_the_limit_named(self) -> None:
        with self.assertRaises(ValueError) as caught:
            carousel_cards.instagram_carousel([Path(f"card-{index:02d}.jpg") for index in range(11)])
        self.assertIn("ten", str(caught.exception))
        self.assertEqual(carousel_cards.INSTAGRAM_CAROUSEL_LIMIT, 10)

    def test_an_empty_deck_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            carousel_cards.instagram_carousel([])


class RenderContractTests(unittest.TestCase):
    """Argument checks that must hold even on a host without Pillow."""

    def test_the_module_and_its_brand_checks_need_no_pillow(self) -> None:
        root = Path(carousel_cards.__file__).resolve().parents[1]
        environment = {**os.environ, "SAU_TESTING": "1", "PYTHONPATH": str(root)}
        result = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(_NO_PILLOW_PROBE)],
            cwd=str(root), env=environment, capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("no-pillow-ok", result.stdout)

    def test_unknown_brand_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError) as caught:
                carousel_cards.render_carousel(
                    [{"role": "title", "title": "A title", "body": ""}], tmp, brand="no-such-brand"
                )
        self.assertIn("unknown carousel brand", str(caught.exception))

    def test_more_than_ten_slides_are_rejected(self) -> None:
        slides = [{"role": "explanation", "title": f"Card {index}", "body": "Body."} for index in range(11)]
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError) as caught:
                carousel_cards.render_carousel(slides, tmp, brand="nw")
        self.assertIn("ten", str(caught.exception))

    def test_width_must_match_the_renderer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                carousel_cards.render_carousel(
                    [{"role": "title", "title": "A title", "body": ""}], tmp, brand="nw", width=1000
                )

    def test_brand_palettes_only_override_the_accent(self) -> None:
        from myUtils.repurpose.visuals import PALETTES
        for brand in ("nw", "sw", "teaching"):
            with self.subTest(brand=brand):
                palette = carousel_cards.brand_palette(brand)
                self.assertIn(palette["theme"], PALETTES)
                for field in ("background", "text", "muted"):
                    self.assertEqual(palette[field], PALETTES[palette["theme"]][field])


@unittest.skipUnless(
    _rendering_available(), "Pillow and the Traditional-Chinese brand fonts are required"
)
class RenderingTests(unittest.TestCase):
    def test_planned_deck_renders_as_ordered_jpeg_cards(self) -> None:
        from PIL import Image

        slides = carousel_cards.plan_slides(ARTICLE, max_slides=3)
        with tempfile.TemporaryDirectory() as tmp:
            paths = carousel_cards.render_carousel(slides, tmp, brand="teaching")
            self.assertEqual(
                [path.name for path in paths],
                [f"{index:02d}.jpg" for index in range(1, len(slides) + 1)],
            )
            for path in paths:
                self.assertTrue(path.is_file())
                self.assertGreater(path.stat().st_size, 0)
                with Image.open(path) as image:
                    self.assertEqual(image.size, (1080, 1350))

    def test_rerendering_replaces_its_own_cards(self) -> None:
        slides = carousel_cards.plan_slides(ARTICLE, max_slides=2)
        with tempfile.TemporaryDirectory() as tmp:
            first = carousel_cards.render_carousel(slides, tmp, brand="sw")
            second = carousel_cards.render_carousel(slides, tmp, brand="sw")
            self.assertEqual(first, second)
            self.assertEqual(len(second), len(slides))


class LongParagraphSplitTests(unittest.TestCase):
    """A body that will not fit its card must be split by the planner.

    Real Notion articles carry single paragraphs of 1000-3000 characters, and
    the renderer refuses a body it cannot lay out (RepurposeError
    ``body_overflow``) rather than truncating it. Planning must therefore bound
    every body before rendering.
    """

    def _article(self):
        para = ("This sentence is repeated to build a deliberately long paragraph. " * 40).strip()
        return "Short title here.\n\n" + para + "\n\nFinal call to action."

    def test_long_paragraph_becomes_bounded_slides(self) -> None:
        article = self._article()
        slides = carousel_cards.plan_slides(article, max_slides=8)
        self.assertLessEqual(len(slides), 8)
        self.assertEqual(slides[0]["role"], "title")
        self.assertEqual(slides[-1]["role"], "action")
        for index, slide in enumerate(slides):
            self.assertLessEqual(len(slide["body"]), carousel_cards.MAX_BODY_CHARS, index)
            if index:
                # Splitting must never invent text.
                self.assertIn(slide["body"], article, index)

    def test_split_helper_prefers_sentence_boundaries(self) -> None:
        block = "First sentence here. Second sentence here. Third one."
        pieces = carousel_cards._split_long(block, limit=25)
        self.assertGreater(len(pieces), 1)
        for piece in pieces:
            self.assertLessEqual(len(piece), 25)
            self.assertIn(piece, block)


class VideoTimingBridgeTests(unittest.TestCase):
    """repurpose.video.timing() must accept the planner's slide shape.

    The two modules were written independently: the repurpose renderer emits
    ``lines``, plan_slides emits ``body``. Indexing only ``lines`` raised a bare
    KeyError, which told a caller nothing about what was wrong.
    """

    def test_six_planner_slides_stay_within_the_reading_budget(self) -> None:
        from myUtils.repurpose import video

        slides = [{"role": "explanation", "title": "T", "body": ""} for _ in range(6)]
        times = video.timing(slides)
        self.assertEqual(len(times), 6)
        self.assertEqual(sum(times), 45)

    def test_an_over_long_body_raises_the_documented_error_not_keyerror(self) -> None:
        from myUtils.repurpose import contracts, video

        slides = [{"role": "action", "title": "T", "body": "x" * 600}]
        with self.assertRaises(contracts.RepurposeError):
            video.timing(slides)

    def test_the_lines_shape_still_works(self) -> None:
        from myUtils.repurpose import video

        slides = [{"title": "T", "lines": []} for _ in range(6)]
        self.assertEqual(len(video.timing(slides)), 6)


if __name__ == "__main__":
    unittest.main()
