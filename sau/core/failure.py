"""Failure taxonomy and the policy table that decides what each one means.

A failure kind is an enum, never a string, and every kind must have a policy:
``policy_for`` raises on a missing entry so a new kind fails the build instead
of silently becoming "unclassified" in production.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Literal, Sequence


class FailureKind(str, Enum):
    AUTH = "auth"            # a human must reauthorise
    CONFIG = "config"        # a human must change a setting
    QUOTA = "quota"          # clears itself
    RATE = "rate"            # clears itself, quickly
    MISSING = "missing"      # will never exist
    INTEGRITY = "integrity"  # bytes are wrong or incomplete
    IDENTITY = "identity"    # the source cannot be named exactly
    POLICY = "policy"        # platform rules: nudity, length, format
    TRANSPORT = "transport"  # network or timeout
    UNKNOWN = "unknown"      # classify before doing anything else


ScopeAction = Literal["none", "pause_credential", "pause_platform"]
Owner = Literal["operator", "system", "content"]
Alert = Literal["never", "on_scope_transition", "immediate"]


@dataclass(frozen=True)
class Policy:
    retryable: bool
    max_attempts: int
    backoff_s: tuple[int, ...]
    scope_action: ScopeAction
    owner: Owner
    alert: Alert

    def delay_for(self, attempt: int) -> int:
        if not self.retryable or attempt < 1:
            return 0
        index = min(attempt - 1, len(self.backoff_s) - 1)
        return self.backoff_s[index] if self.backoff_s else 0


POLICY: dict[FailureKind, Policy] = {
    FailureKind.AUTH:      Policy(False, 1, (),             "pause_credential", "operator", "on_scope_transition"),
    FailureKind.CONFIG:    Policy(False, 1, (),             "pause_platform",   "operator", "on_scope_transition"),
    FailureKind.QUOTA:     Policy(True,  6, (900, 1800),    "none",             "system",   "never"),
    FailureKind.RATE:      Policy(True,  8, (60, 300),      "none",             "system",   "never"),
    FailureKind.MISSING:   Policy(False, 1, (),             "none",             "content",  "never"),
    FailureKind.INTEGRITY: Policy(False, 1, (),             "none",             "content",  "never"),
    FailureKind.IDENTITY:  Policy(False, 1, (),             "none",             "content",  "never"),
    FailureKind.POLICY:    Policy(False, 1, (),             "none",             "operator", "never"),
    FailureKind.TRANSPORT: Policy(True,  5, (30, 120, 600), "none",             "system",   "never"),
    FailureKind.UNKNOWN:   Policy(False, 1, (),             "pause_platform",   "operator", "immediate"),
}

#: Kinds that prove the provider never accepted the content.
DEFINITIVE_NON_DELIVERY: frozenset[FailureKind] = frozenset(
    {FailureKind.AUTH, FailureKind.CONFIG, FailureKind.POLICY, FailureKind.MISSING,
     FailureKind.INTEGRITY, FailureKind.IDENTITY}
)


def policy_for(kind: FailureKind | str) -> Policy:
    resolved = kind if isinstance(kind, FailureKind) else FailureKind(str(kind))
    try:
        return POLICY[resolved]
    except KeyError:  # pragma: no cover - guarded by tests, kept as a fence
        raise ValueError(f"no policy for failure kind {resolved!r}") from None


def is_definitive_non_delivery(kind: FailureKind | str) -> bool:
    resolved = kind if isinstance(kind, FailureKind) else FailureKind(str(kind))
    return resolved in DEFINITIVE_NON_DELIVERY


def missing_policies(kinds: Sequence[FailureKind] | None = None) -> list[FailureKind]:
    return [kind for kind in (kinds or list(FailureKind)) if kind not in POLICY]
