# Offsite recovery and release watchdog (N1/N3)

These are **templates, not installed jobs**. Keep the existing two-minute CI watcher, thirty-minute gate and all original release checks. The separate once-per-minute inbox watcher is not the deployer. Inventory existing backups, remote ownership, alert routing and schedules first. Never infer recoverability from the old counter or a local deployment snapshot. Rotate the credential exposed by the retired share-upload implementation and restrict access to old archives; preserve last-good copies.

## Prerequisites and trust boundary

Use Linux, Python 3.10+ (stdlib), `age`, `rclone`, local Docker and a trusted PATH. Use an operations account with normal access to the project, its logs and the release lock. Set `SAU_PROJECT_DIR` to the absolute runtime root (default: parent of scripts). Use protected service environment files **outside** the checkout. Do not source the app `.env` or put secrets in timers or command lines.

* Both recovery jobs: `SAU_BACKUP_REMOTE=drstore:sau/daily` (example only), a named rclone remote and dedicated prefix in a different failure domain. Check the configured backend really is offsite; a name alone cannot prove that. Use separate scoped rclone profiles (`RCLONE_CONFIG`), writer with create/read but no delete, drill read-only. Require provider immutability/versioning and at least 45 daily generations, plus monthly retention per policy. No script deletes or replaces remote generations. Set `TMPDIR` to a private encrypted scratch filesystem outside the project with space for multiple DB/archive copies; monitor capacity and check for orphaned `sau-private-*` directories after hard kills.
* Daily only: `SAU_AGE_RECIPIENT` is the approved native age public recipient. Independently escrow the private identity. `SAU_CONFIG_ESCROW_REF` is a versioned opaque reference (letters/digits/dot/hyphen/underscore), **not** credentials. Before enabling, escrow the matching `.env`, `conf.py`, cookie/storage secrets and provider keys separately, and record the configuration, key, media storage and image recovery owners. Update the reference when configuration changes; test access independently. Neither config files nor the checkout go into this backup. Retain the exact image by ID, source revision and deployment receipts outside the host.
* Monthly only: provision `SAU_AGE_IDENTITY` as an absolute non-symlink file, mode 0400/0600, only during the drill. Prefer a dedicated recovery host with the matching image preloaded, a fresh authenticated copy of `logs/ops/backup.json` and no production volumes. For a separate host, transfer `drill*.json` evidence back to the monitored `logs/ops` directory through the trusted evidence channel. Restrict egress to the retrieval endpoint; the restored web process is always network-isolated.
* Treat `logs/ops` as private integrity-critical state. Independently collect and protect `history/*.json` after each run, including the ciphertext digest, outside the host and outside the writer's authority. Do not substitute a digest supplied by the same untrusted object store. Never paste app rows, remote paths, key material or raw manifests into a ticket.

## Scheduling templates

Preview only: `bash scripts/sau-daily-backup.sh --dry-run`, `python3 -B scripts/offsite_backup.py drill --dry-run`, `bash scripts/restore.sh --dry-run`, `CI_WATCH_DRY_RUN=1 bash scripts/ci-watch.sh`, `bash scripts/gate-new-revision.sh --dry-run`. No reads from the remote, locks, writes or cron changes. `restore.sh --verify-only` is **not** a preview; it performs real verification.

Use separate systemd timers, not the monitored crontab. Example `sau-recovery@.service` (instantiate `backup` and `drill`; replace user, paths and local on-call adapter after approval):

```ini
[Unit]
Description=SAU %i
OnFailure=ops-page@%n.service
[Service]
Type=oneshot
User=will
WorkingDirectory=/home/will/social-auto-upload
UMask=0077
EnvironmentFile=/etc/sau/%i.env
ExecStart=/usr/bin/python3 -B scripts/offsite_backup.py %i
TimeoutStartSec=4h
```

`sau-recovery@backup.timer` below. Copy to `sau-recovery@drill.timer` with `OnCalendar=*-*-01 08:17:00 UTC` (monthly after backup). An instance timer activates the matching service.

```ini
[Timer]
OnCalendar=*-*-* 02:17:00 UTC
Persistent=true
[Install]
WantedBy=timers.target
```

`sau-ops-check.service` uses the same `[Unit]`/`[Service]` settings except `Description=SAU watchdog`, `EnvironmentFile=/etc/sau/capacity.env`, `TimeoutStartSec=60s`, `ExecStart=/usr/bin/python3 -B scripts/ops_watchdog.py . check --shadow`. `sau-ops-check.timer` uses the timer template above with `OnCalendar=*-*-* *:0/5:00 UTC` and `AccuracySec=1s`. Review JSON output in the journal first. Remove `--shadow` for nonzero exit on alerts; connect `OnFailure` to a tested, deduplicating local pager and have an external clock page on missing check results (host or timer failure). No pager or credentials are bundled.

## What counts as success

* Backup checks the CI marker against both container image IDs and revision labels under `logs/ci-watch.lock`, takes an online SQLite snapshot (including committed WAL), then verifies an isolated restore. Private staging contains only snapshot, checksum, manifest and at most one local media sample. Manifest includes schema fingerprint, counts per status for campaigns/jobs/targets, artifact IDs and source paths, sample size/SHA-256, version and escrow reference. Only age ciphertext is uploaded. A fresh full download must match the original size and SHA-256 before `logs/ops/backup.json` advances. Retain the separate media originals: this is not a full media mirror. `sampled=false` preserves DB protection but alerts; provide a referenced, readable media file under `generated`, `videoFile` or `uploads` (up to 256 MiB) and rerun.
* Drill retrieves that exact object from a verified receipt at most 36 hours old, checks ciphertext, decrypts privately, allowlists regular members and verifies snapshot checksum. It restores to a new disposable DB, checks SQLite integrity, schema, status counts, sources and sample checksum. Only the isolated copy enters the pinned image via stdin to tmpfs: no binds, pulls, network, worker or production settings. Image revision, application schema readiness and WSGI startup without new background threads must pass before `drill.json` advances. A drill never applies a DB to production.
* Both jobs record start, success, duration and per-run history (Unix seconds); inspect `*-attempt.json` for failure phase. Lock contention, wrong key, missing image, changed revisions or failed verification: alert, investigate and retry after resolution. Never break the lock, replace the previous success receipt with a failed attempt or delete suspect generations. Alert on stale/missing backup (>36 h), drill (>35 days), failed attempts or runs >4 h. Measure snapshot age and total recovery time including manual steps; RPO ≤24 h and RTO ≤4 h are targets, not guarantees.
* For separately authorized disaster recovery, fetch a known-good generation, compare ciphertext SHA-256 to the independently held receipt, decrypt to private scratch with `age -d -i` and create a matching `sha256sum` sidecar for the **decrypted basename** there. Use `restore.sh --file PATH --verify-only`; `--latest`/`--list` refer to old unencrypted backups, not these objects. Retrieve escrowed settings and verify media against trusted sources. Only after stopping all writers and explicit approval use `restore.sh --file PATH --offline`; retain pause, original DB and evidence. Reconcile deliveries and validate migration, image and both roles before any authorized restart. Never auto-restore as deployment rollback.

## Release clock and capacity

* `logs/ops/{ci,gate}-tick.json` tracks invocations even on a busy lock. `{ci,gate}.json` tracks the owner start, last successful cycle, stage/progress and target separately. A lock skip never updates owner progress. Failed fetch, divergent history and failed commands alert even when cron exits zero. `paused` is not success. `waiting_gate` does not page on each invocation; investigate the same target waiting >4 h. Healthy no-op/receipt-present cycles are not new deploys; only `logs/ci-watch.state` marks a deployed revision.
* Missing CI tick >10 min or gate tick >65 min alerts on the next five-minute check. Inspect scheduler, lock owner, gate containers and stage logs before intervening. Stalled start/fetch/identity: 10 min; other stages: 95 min (42 min backend is normal; default component budget 90 min); combined local gate fallback: three stage budgets. Long external lock contention alerts independently. Review progress limits if changing the gate budget. Do not bypass receipt, drain, pause or rollback controls.
* Monitor runtime, DB, backups, ops, temporary and Docker filesystems. Set `SAU_DOCKER_DATA` to the accessible Docker data mount if not `/var/lib/docker`. Watchdog warns at 75% used, critical at 85%. Build preflights reject unreadable or insufficient space. `SAU_BUILD_MIN_GIB=15` applies to each persistent path; `SAU_BUILD_TMP_MIN_GIB=2` applies to `TMPDIR` (default `/tmp`, sometimes a separate 12 GiB tmpfs). A shared volume must pass both checks. Both settings must be positive integers. Size for measured build, snapshot, encoding and rollback peaks in **all** relevant service and cron environments. Shadow first with `SAU_BUILD_SHADOW=1` for these new capacity checks only. Existing memory, disk and release gates remain mandatory. Never delete active, rollback or last-good recovery data.
* Rollback: withdraw only the new timers or revert the new instrumentation via normal release review; capacity-only rollback can use shadow mode. Do not modify the existing watcher/gate schedules, remove gates, reactivate the old plaintext wrapper or purge receipts and retained generations.

## Overdue social publications

- Check the exact target's route and `readiness.reasonCode` in Jobs/Calendar, or use `python -m myUtils.queue_doctor --json` (without `--apply`). `media_classification_required` is a pre-send classification/evidence hold; `daily_publish_cap` is capacity, not a provider rejection. Neither spends an attempt. Do not increase the cap to repair one overdue post.
- A new prepared campaign can inherit the operator's SFW filename tag only from verified registered sources. The queue binds that evidence to the campaign and the exact ordered artifact IDs and hashes. A client `sfw` flag, unknown/mixed source or missing evidence never opts out. Existing targets are not backfilled or resubmitted on upgrade; reconcile any prior receipt and review the exact source, copy, destination and schedule before authorizing a fresh publication.
- Threads public posts use the normal publish queue; there is no dedicated `/threads/send` and Threads has no DM route. A managed route uses Sociamonials' generic posts API with network `thrd`, not a Threads-specific endpoint. Before moving an account from managed to Direct, verify its exact native Threads identity and publishing grant, and reconcile outstanding provider receipts. For a Direct-only account, explicitly set `publishingProvider` to `direct` and `sociamonials` to JSON `null` so older account/profile mappings cannot silently serve as backup. This does not change the provider of an existing receipt.
