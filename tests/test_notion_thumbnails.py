"""The operator's Notion ``Featureimg`` must become the video's thumbnail.

``prepared_publishers._find_thumbnail`` picks up an image sitting beside the
video with the same stem, so the bridge is: fetch the Notion file, letterbox it
to 1280x720 and write it there. Letterboxing (not cropping) matters - a cover
chosen for its subject must not lose that subject to a 16:9 crop.

Nothing here may block a publish: every failure path returns None.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from myUtils import notion_thumbnails


def _write_png(path: Path, width: int, height: int, colour=(255, 0, 0)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (width, height), colour).save(path, format="PNG")
    return path


def _fake_fetch(url, destination, *, timeout=30):
    _write_png(Path(destination), 400, 400, (0, 128, 255))
    return Path(destination)


def _failing_fetch(url, destination, *, timeout=30):
    raise notion_thumbnails.ThumbnailError("featureimg_fetch_failed: test")


class NormaliseTests(unittest.TestCase):
    def test_wide_image_is_letterboxed_not_cropped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = _write_png(Path(tmp) / "wide.png", 4000, 2000, (255, 0, 0))
            target = notion_thumbnails.normalise_image(source, Path(tmp) / "out.jpg")
            self.assertEqual(Image.open(target).size, notion_thumbnails.THUMBNAIL_SIZE)
            with Image.open(target) as result:
                # 4000x2000 fits to 1280x640, so there are 40px bars top and
                # bottom. The subject survives; the frame is padded.
                red = result.getpixel((640, 360))
                pad = result.getpixel((640, 5))
            self.assertGreater(red[0], 200)
            self.assertLess(red[1], 60)
            self.assertLess(pad[0], 40)

    def test_tall_image_is_letterboxed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = _write_png(Path(tmp) / "tall.png", 1000, 3000, (0, 0, 255))
            target = notion_thumbnails.normalise_image(source, Path(tmp) / "out.jpg")
            with Image.open(target) as result:
                self.assertEqual(result.size, notion_thumbnails.THUMBNAIL_SIZE)
                pad = result.getpixel((5, 360))
            self.assertLess(pad[0], 40)

    def test_undecodable_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "not-an-image.png"
            source.write_bytes(b"this is not a png")
            with self.assertRaises(notion_thumbnails.ThumbnailError):
                notion_thumbnails.normalise_image(source, Path(tmp) / "out.jpg")


class SiblingPathTests(unittest.TestCase):
    def test_thumbnail_sits_beside_the_video_with_its_stem(self) -> None:
        self.assertEqual(
            notion_thumbnails.sibling_path_for("/media/clip__sfw.mp4"),
            Path("/media/clip__sfw.jpg"),
        )


class EnsureThumbnailTests(unittest.TestCase):
    def test_no_url_means_no_thumbnail(self) -> None:
        self.assertIsNone(notion_thumbnails.ensure_thumbnail("", "/media/clip.mp4"))
        self.assertIsNone(notion_thumbnails.ensure_thumbnail("   ", "/media/clip.mp4"))

    def test_successful_fetch_writes_a_normalised_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "clip.mp4"
            media.write_bytes(b"video")
            result = notion_thumbnails.ensure_thumbnail(
                "https://files.notion/cover.png", media, fetch=_fake_fetch
            )
            self.assertEqual(result, Path(tmp) / "clip.jpg")
            with Image.open(result) as image:
                self.assertEqual(image.size, notion_thumbnails.THUMBNAIL_SIZE)

    def test_existing_thumbnail_is_reused_without_refetching(self) -> None:
        calls: list[str] = []

        def counting_fetch(url, destination, *, timeout=30):
            calls.append(str(url))
            return _fake_fetch(url, destination, timeout=timeout)

        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "clip.mp4"
            media.write_bytes(b"video")
            existing = Path(tmp) / "clip.jpg"
            _write_png(existing, 10, 10)
            result = notion_thumbnails.ensure_thumbnail(
                "https://files.notion/cover.png", media, fetch=counting_fetch
            )
            self.assertEqual(result, existing)
            self.assertEqual(calls, [])

    def test_failure_returns_none_and_leaves_no_partial_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "clip.mp4"
            media.write_bytes(b"video")
            result = notion_thumbnails.ensure_thumbnail(
                "https://files.notion/cover.png", media, fetch=_failing_fetch
            )
            self.assertIsNone(result)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["clip.mp4"])


class UrlGuardTests(unittest.TestCase):
    def test_non_http_urls_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("file:///etc/passwd", "/etc/passwd", "ftp://x/y.png", ""):
                with self.subTest(url=bad):
                    with self.assertRaises(notion_thumbnails.ThumbnailError):
                        notion_thumbnails.fetch_featureimg(bad, Path(tmp) / "x.png")


if __name__ == "__main__":
    unittest.main()
