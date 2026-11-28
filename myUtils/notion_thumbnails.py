"""Use the thumbnail the operator already picked in Notion.

``prepared_publishers._find_thumbnail`` falls back to a file sitting next to the
video with the same stem. Notion rows carry that exact image in ``Featureimg``,
but nothing read it, so every YouTube upload got whatever frame the publisher
guessed instead of the operator's chosen cover.

The bridge is deliberately small: fetch the Notion file, letterbox it to
1280x720 (YouTube's recommended thumbnail size) and write it beside the video
using the video's own stem. ``_find_thumbnail`` then finds it with no change to
the publisher, and nothing here can block a publish - every failure returns
None.
"""

from __future__ import annotations

import urllib.error
import urllib.request
from pathlib import Path

#: YouTube's recommended thumbnail size.
THUMBNAIL_SIZE = (1280, 720)
#: A Notion-hosted image is never legitimately this large.
MAX_FETCH_BYTES = 25 * 1024 * 1024
_ALLOWED_SCHEMES = ("https://", "http://")


class ThumbnailError(ValueError):
    """A Featureimg could not be turned into a usable thumbnail."""


def _open_url(url: str, *, timeout: int):
    if not isinstance(url, str) or not url.strip().lower().startswith(_ALLOWED_SCHEMES):
        # Never read local paths or exotic schemes from a remote document.
        raise ThumbnailError("featureimg_url_not_http")
    request = urllib.request.Request(url.strip(), headers={"User-Agent": "sau-thumbnail/1"})
    return urllib.request.urlopen(request, timeout=timeout)


def fetch_featureimg(url: str, destination: Path, *, timeout: int = 30) -> Path:
    """Download ``url`` to ``destination``, bounded and type-checked."""

    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    try:
        with _open_url(url, timeout=timeout) as response, destination.open("wb") as handle:
            content_type = str(response.headers.get("Content-Type") or "")
            if content_type and not content_type.lower().startswith("image/"):
                raise ThumbnailError("featureimg_not_an_image")
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_FETCH_BYTES:
                    raise ThumbnailError("featureimg_too_large")
                handle.write(chunk)
    except ThumbnailError:
        destination.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, OSError, ValueError) as exc:
        destination.unlink(missing_ok=True)
        raise ThumbnailError(f"featureimg_fetch_failed: {type(exc).__name__}") from exc
    if written == 0:
        destination.unlink(missing_ok=True)
        raise ThumbnailError("featureimg_empty")
    return destination


def normalise_image(source: str | Path, destination: str | Path,
                    *, size: tuple[int, int] = THUMBNAIL_SIZE) -> Path:
    """Letterbox ``source`` into ``size`` without cropping or distorting.

    Padding keeps the operator's framing intact; cropping a cover to 16:9 is how
    a carefully chosen image loses its subject.
    """

    from PIL import Image

    source, destination = Path(source), Path(destination)
    width, height = int(size[0]), int(size[1])
    if width <= 0 or height <= 0:
        raise ThumbnailError("invalid_thumbnail_size")
    try:
        with Image.open(source) as raw:
            image = raw.convert("RGB")
            image.thumbnail((width, height), Image.LANCZOS)
            canvas = Image.new("RGB", (width, height), (0, 0, 0))
            canvas.paste(image, ((width - image.width) // 2, (height - image.height) // 2))
            destination.parent.mkdir(parents=True, exist_ok=True)
            canvas.save(destination, format="JPEG", quality=90, optimize=True)
    except (OSError, ValueError) as exc:
        raise ThumbnailError(f"featureimg_not_decodable: {type(exc).__name__}") from exc
    return destination


def sibling_path_for(media_path: str | Path) -> Path:
    """Where the publisher already looks for a thumbnail: same stem, image suffix."""

    return Path(media_path).with_suffix(".jpg")


def ensure_thumbnail(url: str, media_path: str | Path, *, timeout: int = 30,
                     fetch=fetch_featureimg) -> Path | None:
    """Make ``Featureimg`` available beside ``media_path``, or return None.

    Best-effort by contract: a missing or broken image must never stop a publish,
    it only means the provider keeps its own default thumbnail.
    """

    if not url or not str(url).strip():
        return None
    target = sibling_path_for(media_path)
    if target.is_file() and target.stat().st_size > 0:
        return target
    temporary = target.with_name(target.name + ".part")
    try:
        fetch(str(url), temporary, timeout=timeout)
        normalise_image(temporary, target)
        return target
    except (ThumbnailError, OSError):
        return None
    finally:
        # The .part file is never a valid thumbnail; leaving it beside the video
        # would make _find_thumbnail pick up a half-written image.
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass


__all__ = [
    "THUMBNAIL_SIZE",
    "ThumbnailError",
    "ensure_thumbnail",
    "fetch_featureimg",
    "normalise_image",
    "sibling_path_for",
]
