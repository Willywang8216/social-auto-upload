"""Resolve a name from ``sau_backend`` on first use, not at import time.

A blueprint cannot import the monolith at module level: ``sau_backend`` calls
``init_extensions(app)`` part-way through its own module body, that call
registers the blueprints, and the blueprint's import of ``sau_backend`` would
then hit a partially initialised module. Python reports it as a circular import.

Deferring the lookup to first use breaks the cycle without asking either side to
change its startup order. This is a temporary bridge for the S6 extraction: as
each group's helpers move into ``sau_app``, the corresponding lookup disappears.
"""
from __future__ import annotations

from typing import Any

__all__ = ["legacy"]

_CACHE: dict[str, Any] = {}


def legacy(name: str) -> Any:
    """``sau_backend.<name>``, imported on first use."""
    if name not in _CACHE:
        import sau_backend  # local import: see module docstring

        _CACHE[name] = getattr(sau_backend, name)
    return _CACHE[name]
