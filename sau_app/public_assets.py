"""Frontend asset resolution, with the repository root passed in.

``sau_backend`` computed these from ``dirname(__file__)``, which is the
repository root only because the monolith happens to sit there. Any module that
moves out of the root -- a blueprint, for instance -- would silently resolve
them somewhere else. Taking the root as an argument makes the dependency
explicit and lets routes leave the monolith without changing where files are
looked up.

The fallback chain is deliberately unchanged: built SPA first, then the source
tree, then the repository root, because older deployments put these files in
different places.
"""
from __future__ import annotations

from pathlib import Path

__all__ = ["source_dir", "dist_dir", "public_dir", "index_dir", "assets_dir", "public_asset"]


def source_dir(root: Path) -> Path:
    return Path(root) / "sau_frontend"


def dist_dir(root: Path) -> Path:
    return source_dir(root) / "dist"


def public_dir(root: Path) -> Path:
    return source_dir(root) / "public"


def index_dir(root: Path) -> Path:
    """Where ``index.html`` lives, in the same order the monolith used."""
    built = dist_dir(root)
    if (built / "index.html").exists():
        return built
    source = source_dir(root)
    if (source / "index.html").exists():
        return source
    return Path(root)


def assets_dir(root: Path) -> Path:
    """Where the hashed Vite chunks live."""
    built = dist_dir(root)
    if (built / "assets").exists():
        return built / "assets"
    public = public_dir(root)
    if (public / "assets").exists():
        return public / "assets"
    return Path(root) / "assets"


def public_asset(root: Path, filename: str) -> tuple[Path, str]:
    """Resolve one public file to ``(directory, filename)`` for send_from_directory."""
    built = dist_dir(root)
    if (built / filename).exists():
        return built, filename
    public = public_dir(root)
    if (public / filename).exists():
        return public, filename
    return index_dir(root), filename
