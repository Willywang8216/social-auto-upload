"""What counts as a successful deploy.

The December audit found ``ci-watch.sh`` and ``deploy-local.sh`` declaring
success from ``healthz == 200`` alone. A container that is still starting
answers 200, a container running yesterday's image answers 200, and a container
whose tests never ran answers 200. The host, the container and the registry then
drifted apart silently -- three different revisions all claiming to be "current".

This module is the decision, separated from the shell so it can be tested and so
the scripts cannot quietly re-implement it. A deploy passes only when:

1. the tests actually ran, and passed;
2. the smoke check passed;
3. the revision answering traffic is the revision that was built.

Anything unknown fails closed: ``tests_ran=False`` is a failure, not a warning.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

OK = "ok"
TESTS_NOT_RUN = "tests_not_run"
TESTS_FAILED = "tests_failed"
SMOKE_FAILED = "smoke_failed"
REVISION_MISSING = "revision_missing"
REVISION_MISMATCH = "revision_mismatch"


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason_code: str = OK
    detail: str = ""

    def as_heartbeat(self, *, revision: str, now: datetime | None = None) -> dict:
        """The payload the gate writes on every run, pass or fail.

        A stale heartbeat is an alert in its own right (LAYOUT#6): a gate that
        stops writing must be noticed, so this is written even when the gate
        refuses the deploy.
        """
        moment = now if now is not None else datetime.now(timezone.utc)
        return {
            "revision": revision,
            "ok": self.ok,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "checked_at": moment.replace(microsecond=0).isoformat(),
        }


def evaluate(
    *,
    revision: str | None,
    deployed_revision: str | None,
    tests_ran: bool,
    tests_exit: int,
    smoke_exit: int,
) -> Verdict:
    """Decide whether a deploy may be called successful."""
    if not revision or not str(revision).strip():
        return Verdict(False, REVISION_MISSING, "the built revision is unknown")

    if not tests_ran:
        return Verdict(False, TESTS_NOT_RUN,
                       "no test run was recorded for this deploy")

    if int(tests_exit) != 0:
        return Verdict(False, TESTS_FAILED, f"pytest exited {int(tests_exit)}")

    if int(smoke_exit) != 0:
        return Verdict(False, SMOKE_FAILED, f"smoke check exited {int(smoke_exit)}")

    if not deployed_revision or str(deployed_revision).strip() != str(revision).strip():
        return Verdict(False, REVISION_MISMATCH,
                       f"serving {deployed_revision!r}, built {revision!r}")

    return Verdict(True)
