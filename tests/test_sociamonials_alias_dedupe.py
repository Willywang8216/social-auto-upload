"""One image declared twice must not demand a carousel.

Targets 8297 / 8305 / 8306 (Bluesky) carried the *same* image twice: the
watermarked original (``artifact_kind: "watermarked_image"``) and its published
alias (``artifact_kind: "local"``) sharing a ``local_path`` and a sha256.
``_required_capabilities`` counted two images, therefore required
``"carousel"``, which no Bluesky Sociamonials profile grants ??so the backup leg
died as ``configuration`` ("Exact destination lacks required original-content
capabilities") while the bytes were perfectly publishable.

The guard that matters: two genuinely different images must still require a
carousel, and must still both be uploaded.
"""
from myUtils import sociamonials_fallback as sf

SHA = "eb2a6f287c041d4ed55828100dd821a6c83ed41478ec392b7b00d50cac86278e"


def _alias_payload():
    return {"artifacts": [
        {"artifact_kind": "watermarked_image",
         "local_path": "generated/x/Post 83__nsfw-watermarked_image.jpg",
         "metadata": {"sha256": SHA}},
        {"artifact_kind": "local",
         "local_path": "generated/x/Post 83__nsfw-watermarked_image.jpg",
         "sha256": SHA,
         "public_url": "https://example.test/x.jpg"},
    ]}


def test_alias_pair_collapses_to_one_image():
    assert len(sf.collect_media(_alias_payload())) == 1


def test_alias_pair_does_not_require_carousel():
    required = sf._required_capabilities(_alias_payload())
    assert "carousel" not in required
    assert "image" in required


def test_two_different_images_still_require_carousel():
    payload = {"artifacts": [
        {"local_path": "generated/a.jpg", "sha256": "a" * 64},
        {"local_path": "generated/b.jpg", "sha256": "b" * 64},
    ]}
    assert "carousel" in sf._required_capabilities(payload)
    assert len(sf.collect_media(payload)) == 2


def test_same_path_with_a_different_digest_is_not_collapsed():
    payload = {"artifacts": [
        {"local_path": "generated/a.jpg", "sha256": "a" * 64},
        {"local_path": "generated/a.jpg", "sha256": "b" * 64},
    ]}
    assert len(sf.collect_media(payload)) == 2

