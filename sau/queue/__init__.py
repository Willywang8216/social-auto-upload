"""SQLite-backed publication queue.

Four concerns, one per module:

``db``         connections, the 14-day horizon constant, the clock, transactions
``claim``      leases: ``claim_next`` hands a publication to exactly one worker
``write``      the only code that changes ``publication.state``
``admission``  the gate every publication passes before it is queued
``audit``      the append-only trail and the invariants it can be checked against

Everything is stdlib plus ``sqlite3``. The state machine itself lives in
:mod:`sau.core.transitions` and the content rules in :mod:`sau.core.policy`; this
package only persists their decisions.
"""
