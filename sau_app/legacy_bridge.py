"""Resolve a name from ``sau_backend`` on first use, not at import time.

A blueprint cannot import the monolith at module level: ``sau_backend`` calls
``init_extensions(app)`` part-way through its own module body, that call
registers the blueprints, and the blueprint's import of ``sau_backend`` would
then hit a partially initialised module. Python reports it as a circular import.

Deferring the lookup to call time breaks the cycle without asking either side to
change its startup order.

**It is deliberately not cached.** An earlier version memoised the resolved
attribute for speed, which silently broke monkeypatching: a test that patched
``sau_backend._prepare_campaign_media_artifacts`` after the first request still
got the original function, and three campaign tests failed only when run after
others. A module attribute lookup is a dict access -- there was nothing to
optimise, and the cache bought a subtle, order-dependent bug.

This is a temporary bridge for the S6 extraction: as each group's helpers move
into ``sau_app``, the corresponding lookup disappears.
"""
from __future__ import annotations

from typing import Any

__all__ = ["legacy"]


def legacy(name: str) -> Any:
    """``sau_backend.<name>``, resolved now so patches take effect."""
    import sau_backend  # local import: see module docstring

    return getattr(sau_backend, name)
