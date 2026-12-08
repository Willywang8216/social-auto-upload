"""Content-addressed keys and integrity checks for published media.

The December audit's largest single failure category was ``Artifact has no
required SHA256 checksum`` (50 of 73 recovery attempts). The media layer had
four sources -- Drive, rclone, a public URL and the local disk -- and no single
answer to "are these the same bytes?". Object names were derived from the source
file name, so ``IMG_0001.mov`` from two phones could collide, and a re-encoded
artifact could silently replace the one a scheduled post pointed at.

This module is the primitive the rest of WP1/WP-A3 builds on:

* a key is derived from the bytes, never from a name: ``assets/<sha[:2]>/<sha><ext>``
* an object that exists is immutable -- the same key always means the same bytes
* a file is only accepted after its hash matches what the caller declared

It does no I/O beyond hashing a local file, so every rule here is testable
without Drive, S3 or a database.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PREFIX = "assets"
CHUNK = 1024 * 1024

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SAFE_EXT = re.compile(r"^\.[a-z0-9]{1,10}$")

#: Extensions that would make the object executable or un-servable.
FORBIDDEN_EXTENSIONS = frozenset({".exe", ".bat", ".cmd", ".ps1", ".sh", ".js", ".php"})


class IntegrityError(Exception):
    """The bytes on disk are not the bytes that were promised."""


@dataclass(frozen=True)
class Entry:
    """One immutable object in the store."""

    sha256: str
    size: int
    key: str
    mime: str = ""

    def to_dict(self) -> dict:
        return {"sha256": self.sha256, "size": self.size, "key": self.key, "mime": self.mime}


def normalize_sha256(value: object) -> str:
    """Return a lowercase 64-char digest or raise; never guess."""
    text = str(value or "").strip().lower()
    if not _SHA256.match(text):
        raise ValueError(f"not a sha256 digest: {value!r}")
    return text


def extension_for(name: object) -> str:
    """The suffix to append to the object key, or ``""``.

    The suffix is cosmetic: the bytes are what identify the object, and a wrong
    or missing extension must not block a publish. Executable suffixes are
    dropped, because a media store should never hold one.
    """
    suffix = Path(str(name or "")).suffix.lower()
    if not suffix or not _SAFE_EXT.match(suffix):
        return ""
    if suffix in FORBIDDEN_EXTENSIONS:
        return ""
    return suffix


def object_key(sha256: object, name: object = "", *, prefix: str = DEFAULT_PREFIX) -> str:
    """``assets/<first two hex>/<digest><ext>`` -- the only shape a key may take."""
    digest = normalize_sha256(sha256)
    if not re.match(r"^[a-z0-9][a-z0-9/_-]*$", prefix):
        raise ValueError(f"unsafe storage prefix: {prefix!r}")
    return f"{prefix}/{digest[:2]}/{digest}{extension_for(name)}"


def sha256_file(path: str | os.PathLike, *, chunk: int = CHUNK) -> str:
    """Hash a file without reading it all into memory."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def verify_file(path: str | os.PathLike, expected_sha256: object) -> str:
    """Return the digest when it matches ``expected_sha256``; raise otherwise."""
    expected = normalize_sha256(expected_sha256)
    actual = sha256_file(path)
    if actual != expected:
        raise IntegrityError(f"{os.fspath(path)} is {actual}, expected {expected}")
    return actual


def entry_for(path: str | os.PathLike, *, mime: str = "") -> Entry:
    """Describe an existing file as a store entry, hashing it once."""
    p = Path(path)
    digest = sha256_file(p)
    return Entry(sha256=digest, size=p.stat().st_size,
                 key=object_key(digest, p.name), mime=mime)


def assert_object_immutable(existing_sha256: object | None, incoming_sha256: object) -> None:
    """Refuse to overwrite an object with different bytes.

    Called before any upload. Re-uploading the same bytes is a no-op; writing
    different bytes to the same key would break every URL already handed out.
    """
    if existing_sha256 is None:
        return
    if normalize_sha256(existing_sha256) != normalize_sha256(incoming_sha256):
        raise IntegrityError(
            "object already exists with different bytes; keys are immutable"
        )
