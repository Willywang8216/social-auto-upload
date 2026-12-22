# Decision 2026-12-22: freeze `sau_core` until dated slices exist

Status: **accepted by the 2026-12-22 reliability audit**. Reversible.

## Context

`docs/architecture/revamp-20261201.md` set up a strangler migration: `sau_core/`
as pure domain, with `myUtils/` importing it seam by seam (S1-S6).

Measured 2026-12-22:

| Metric | Value |
|---|---:|
| Python LOC, non-test | ~167,400 |
| `sau_core/` | 738 lines (**0.44%**) |
| `myUtils/` (live legacy) | 53,398 lines |
| Slices declared shipped | S1, S2, S3, S4 (partial) |
| Slices remaining | S3b, S5, S6 |

After several weeks the migrated surface is 0.44% of the codebase. That is not a
migration in progress; it is a second vocabulary that new code must satisfy while
almost all behaviour still lives in the legacy modules.

## Decision

1. **Freeze `sau_core`.** No new modules, functions or imports are added to it.
2. Existing `sau_core` seams (`timeframe`, `states`, `failure`, `routing`,
   `adapters`, `contract`) keep working exactly as they are. Nothing is reverted:
   reverting them would churn live code for no reliability gain.
3. A slice may resume only when the commit that resumes it carries **dated exit
   criteria** for that slice and the slice deletes at least as much legacy code as
   it adds.
4. The freeze is lifted by removing this document in the same commit that ships a
   dated slice plan.

## Why not "just finish it"

S5/S6 are a multi-week programme (S6 alone is splitting a 7,364-line, 143-route
monolith behind a budget test). Committing to it without execution capacity
produces exactly the drift this document exists to stop. Freezing is the honest
choice; it costs nothing at runtime and stops the vocabulary from growing.

## Consequences

- New behaviour belongs in the module that already owns it, not in a new seam.
- `sau_core` stays covered by its existing tests.
- The 2026-12-22 audit's simplification programme (cron consolidation, single
  status writer, Postgres-if-needed) is unaffected and does not depend on
  `sau_core` growing.

---

# Appendix: media retention decisions from the same audit

- **`videoFile/_library/` stays local.** `offload_to_drive.sh` keeps `_library/`
  out of the offload because `tools/reddit_schedule.py` used to enumerate it.
  That tool was deleted with the Reddit retirement (`7d4d7f2`), so the rule has
  lost its only consumer. It was **not** removed: the 299 files (142 MB) have no
  verified restore mapping, and removing the guard would upload-and-unlink
  authored source that the worker could never prove provenance for again (the
  same failure that left 18 targets permanently blocked on `identity`).
  Reclaiming that space is a **retention decision for the operator**, not a code
  fix: either accept it as an archive, or rebuild the mapping first.
- **`ops/inbox/watch.py` is live.** It is byte-identical to `sau_inbox/watch.py`
  because `ops/inbox` is bind-mounted into the container at `/app/sau-inbox`,
  which is the path the watcher executes. It is not a stale duplicate.
- **The nine uploader packages with zero accounts are live code.**
  `myUtils/worker.py` and `sau_cli.py` import douyin, ks, kuaishou, tencent,
  xiaohongshu, patreon, bilibili, medium and substack. Zero *accounts* is not
  dead *code*; deleting them would break the platform catalogue.
