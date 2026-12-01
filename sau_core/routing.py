"""Which route publishes this account: native, or the managed provider.

The application answered this question in eight places, five different ways:

    str(cfg.get("publishingProvider") or "direct").strip().lower() == "sociamonials"
    str(cfg.get("publishingProvider") or "direct") == "sociamonials"
    str((account.config or {}).get("publishingProvider") or "direct") != "sociamonials"
    str((account.config or {}).get("publishingProvider") or "direct").lower() == "direct"

Two normalise, two do not; one compares against the managed route and one
against the native route. Every stored value in production happens to be
canonical, so the differences were invisible -- which is precisely the kind of
latent divergence that surfaces later as "it published natively for one account
and nobody knows why".

This module gives one answer, and keeps it a pure predicate: it never raises
because of missing provider configuration, and it never decides routing policy
beyond "what did the operator configure".
"""
from __future__ import annotations

from typing import Any, Mapping

__all__ = [
    "NATIVE", "MANAGED", "UnsupportedRoute",
    "configured_provider", "is_native", "is_managed", "require_known",
]

#: Publish through the platform's own API with this account's credentials.
NATIVE = "direct"
#: Publish through the managed provider instead.
MANAGED = "sociamonials"

_KNOWN = (NATIVE, MANAGED)


class UnsupportedRoute(ValueError):
    """A configured provider this application cannot route to."""


def _config(value: Any) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def configured_provider(config: Any) -> str:
    """The normalised configured route. Absent configuration means native."""
    raw = _config(config).get("publishingProvider")
    return str(raw or NATIVE).strip().lower() or NATIVE


def is_native(config: Any) -> bool:
    """True when this account is configured to publish natively."""
    return configured_provider(config) == NATIVE


def is_managed(config: Any) -> bool:
    """True when this account is configured to publish through the provider.

    An unrecognised provider is *not* managed: callers that need to reject it
    should call :func:`require_known` instead of inferring it here.
    """
    return configured_provider(config) == MANAGED


def require_known(config: Any) -> str:
    """Return the configured route, or raise if it is not one we support."""
    provider = configured_provider(config)
    if provider not in _KNOWN:
        raise UnsupportedRoute(f"Unsupported configured publishing provider: {provider!r}")
    return provider
