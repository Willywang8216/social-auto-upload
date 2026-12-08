"""Media identity is the bytes, not the file name.

The audit's biggest single failure class was "artifact has no required SHA256
checksum" (50 of 73). These tests pin the primitive that removes the class:
keys come from the digest, an existing key may not change bytes, and a file is
only accepted when its hash matches what was declared.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from myUtils import media_cas as cas

DIGEST = hashlib.sha256(b"hello").hexdigest()


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = Path(tmp_path) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_the_key_is_derived_from_the_digest():
    assert cas.object_key(DIGEST, "clip.MOV") == f"assets/{DIGEST[:2]}/{DIGEST}.mov"


def test_two_files_with_the_same_name_get_the_same_key_only_if_the_bytes_match(tmp_path):
    # Same name, different phones: the name must not decide identity.
    a = _write(tmp_path / "phoneA", "IMG_0001.mov", b"one")
    b = _write(tmp_path / "phoneB", "IMG_0001.mov", b"two")
    key_a = cas.object_key(cas.sha256_file(a), a.name)
    key_b = cas.object_key(cas.sha256_file(b), b.name)
    assert key_a != key_b


def test_the_same_bytes_from_different_names_collapse_to_one_object(tmp_path):
    a = _write(tmp_path, "first.mov", b"same")
    b = _write(tmp_path, "second.mov", b"same")
    assert cas.object_key(cas.sha256_file(a), "x.mov") == cas.object_key(cas.sha256_file(b), "y.mov")


def test_an_unsafe_or_unknown_suffix_is_dropped():
    assert cas.object_key(DIGEST, "a.exe") == f"assets/{DIGEST[:2]}/{DIGEST}"
    assert cas.object_key(DIGEST, "a.thisiswaytoolong") == f"assets/{DIGEST[:2]}/{DIGEST}"
    assert cas.object_key(DIGEST, "") == f"assets/{DIGEST[:2]}/{DIGEST}"


def test_the_key_never_contains_the_source_path():
    key = cas.object_key(DIGEST, "../../etc/passwd")
    assert ".." not in key and "etc" not in key


@pytest.mark.parametrize("bad", ["", "zz", DIGEST[:-1], DIGEST + "0", None, "g" * 64])
def test_a_bad_digest_is_rejected(bad):
    with pytest.raises(ValueError):
        cas.normalize_sha256(bad)


def test_an_uppercase_digest_is_normalised_not_rejected():
    assert cas.normalize_sha256(DIGEST.upper()) == DIGEST


def test_an_unsafe_prefix_is_rejected():
    with pytest.raises(ValueError):
        cas.object_key(DIGEST, "a.mov", prefix="../escape")


def test_hashing_matches_hashlib(tmp_path):
    path = _write(tmp_path, "f.bin", b"abc" * 1000)
    assert cas.sha256_file(path) == hashlib.sha256(b"abc" * 1000).hexdigest()


def test_hashing_in_small_chunks_gives_the_same_digest(tmp_path):
    path = _write(tmp_path, "f.bin", b"x" * 5000)
    assert cas.sha256_file(path, chunk=7) == cas.sha256_file(path)


def test_verify_accepts_matching_bytes(tmp_path):
    path = _write(tmp_path, "f.bin", b"payload")
    expected = hashlib.sha256(b"payload").hexdigest()
    assert cas.verify_file(path, expected) == expected


def test_verify_rejects_a_single_flipped_byte(tmp_path):
    path = _write(tmp_path, "f.bin", b"payload")
    with pytest.raises(cas.IntegrityError):
        cas.verify_file(path, hashlib.sha256(b"payloae").hexdigest())


def test_entry_for_hashes_size_and_key_together(tmp_path):
    path = _write(tmp_path, "clip.mp4", b"12345")
    entry = cas.entry_for(path, mime="video/mp4")
    assert entry.size == 5
    assert entry.sha256 == hashlib.sha256(b"12345").hexdigest()
    assert entry.key.endswith(".mp4")
    assert entry.to_dict()["mime"] == "video/mp4"


def test_an_existing_object_may_be_re_uploaded_unchanged():
    cas.assert_object_immutable(DIGEST, DIGEST)  # must not raise


def test_overwriting_an_object_with_new_bytes_is_refused():
    with pytest.raises(cas.IntegrityError):
        cas.assert_object_immutable(DIGEST, hashlib.sha256(b"other").hexdigest())


def test_an_absent_object_is_writable():
    cas.assert_object_immutable(None, DIGEST)
