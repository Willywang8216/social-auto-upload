#!/usr/bin/env bash
# Produce the release-gate receipts the deploy watcher waits for.
#
# scripts/ci-watch.sh refuses to deploy a revision until
# logs/releases/gates/<sha>/backend-3.12.json exists, and those receipts can
# only be produced by a human running scripts/release-gates.sh -- with a paused,
# clean checkout and a pinned toolchain. That made "waiting for an operator
# release" the normal state: fixes were committed, pushed and never shipped.
#
# This runs the same gates, unchanged, for whatever origin/main currently is and
# copies the receipts where the watcher looks. It never deploys and never edits
# a gate: ci-watch still owns pause/drain/snapshot/migrate/verify and picks the
# revision up on its next tick.
#
# Requirements, checked rather than assumed:
#   * the verification image (io.sau.verification-tools=1)
#   * exactly one versioned rules root under ops/toolchains/rules/
#   * no paused or staged release in progress
#
# Usage: scripts/gate-new-revision.sh [--force]
set -euo pipefail
umask 077

if [[ "${1:-}" == --dry-run ]]; then echo 'DRY RUN: would check origin, capacity and run exact revision gates'; exit 0; fi
[[ $# == 0 || ( $# == 1 && "$1" == --force ) ]] || exit 2
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="$ROOT/logs"
LOG="$LOG_DIR/gate-new-revision.log"
LOCK="$LOG_DIR/gate-new-revision.lock"
STATE="$LOG_DIR/ci-watch.state"
VERIFY_IMAGE_TAG="${SAU_VERIFY_IMAGE:-sau-verify-gate:local}"
GATE_BUDGET_SECONDS="${SAU_GATE_BUDGET_SECONDS:-5400}"

mkdir -p "$LOG_DIR"
log() { printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >>"$LOG"; }
beat() { "${SAU_RELEASE_PYTHON:-python3}" "$ROOT/scripts/ops_watchdog.py" "$ROOT" beat gate "$1" "${TARGET:-}" || log 'heartbeat unavailable'; }

# One run at a time; a later tick skips rather than queueing behind a long gate.
exec 9>"$LOCK"
if ! flock -n 9; then
  beat locked
  exit 0
fi
OUTCOME=failed
finish_tick() {
  local rc=$?
  if (( rc != 0 )); then OUTCOME=failed; fi
  beat "$OUTCOME"
  if declare -F cleanup_containers >/dev/null; then cleanup_containers; fi
}
trap finish_tick EXIT
beat start

cd "$ROOT"
FORCE="${1:-}"

if [[ "$FORCE" != "--force" ]]; then
  # A deploy in progress owns the checkout; never gate underneath it.
  if [[ -e "$ROOT/db/publish.pause" || -e "$LOG_DIR/release-staged.json" ]]; then
    OUTCOME=paused
    exit 0
  fi
fi

beat fetch
git fetch -q origin || { OUTCOME=fetch_failed; log "git fetch failed; retrying next tick"; exit 0; }
TARGET="$(git rev-parse origin/main)"
SHORT="${TARGET:0:12}"
[[ "$TARGET" =~ ^[0-9a-f]{40}$ ]]
beat identity

# Remove this run's gate containers whatever the outcome. The success path
# already pruned them, but a *failed* gate kept its containers: nine of them had
# accumulated by 2026-12-01, each holding an exited container and its writable
# layer. Receipts and logs live in ops/verification, so nothing evidential is
# lost by removing the container.
cleanup_containers() {
  docker ps -aq --filter "name=sau-gates-${SHORT}-" --filter status=exited 2>/dev/null \
    | xargs -r docker rm -f >/dev/null 2>&1 || true
}
RECEIPTS="$LOG_DIR/releases/gates/$TARGET"

if [[ -f "$RECEIPTS/backend-3.12.json" && -f "$RECEIPTS/backend-3.13.json" \
      && -f "$RECEIPTS/frontend.json" && "$FORCE" != "--force" ]]; then
  OUTCOME=success
  exit 0
fi

# Only gate what the watcher would deploy: a commit on our own line of history.
LOCAL_HEAD="$(git rev-parse HEAD)"
if ! git merge-base --is-ancestor "$LOCAL_HEAD" "$TARGET"; then
  OUTCOME=diverged
  log "origin/main=$SHORT is not a descendant of local HEAD; refusing to gate"
  exit 0
fi

IMAGE_ID="$(docker image inspect --format '{{.Id}}' "$VERIFY_IMAGE_TAG" 2>/dev/null || true)"
if [[ -z "$IMAGE_ID" ]]; then
  log "verification image $VERIFY_IMAGE_TAG is missing; cannot gate $SHORT"
  exit 1
fi
if [[ "$(docker image inspect --format '{{index .Config.Labels "io.sau.verification-tools"}}' "$IMAGE_ID")" != 1 ]]; then
  log "verification image $VERIFY_IMAGE_TAG lacks the verification-tools label; refusing"
  exit 1
fi

mapfile -t RULE_ROOTS < <(find "$ROOT/ops/toolchains/rules" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | sort)
if (( ${#RULE_ROOTS[@]} != 1 )); then
  log "expected exactly one rules root, found ${#RULE_ROOTS[@]}; refusing to guess"
  exit 1
fi
RULES="${RULE_ROOTS[0]}"

OUT="$ROOT/ops/verification/$TARGET/receipts"
mkdir -p "$OUT"

log "gating $SHORT (budget ${GATE_BUDGET_SECONDS}s)"

# Frontend first: its receipt also exports the KaTeX bundle the backend gates
# require under the same output directory.
run_component() {
  local component="$1"
  beat "launch-$component"
  bash "$ROOT/scripts/vps-gates.sh" "$TARGET" "$component" "$IMAGE_ID" "$RULES" "$OUT" >/dev/null
}

wait_component() {
  local component="$1"
  beat "wait-$component"
  local name="sau-gates-${SHORT}-${component//./-}"
  # Bounded: a hung container must not hold the lock (and the cron slot) all day.
  timeout "$GATE_BUDGET_SECONDS" docker wait "$name" >/dev/null 2>&1 || true
  local status code
  status="$(docker inspect -f '{{.State.Status}}' "$name" 2>/dev/null || echo missing)"
  # A hung suite used to leave its container running forever: the trap only
  # removes *exited* containers, so one stuck run held 6 GB and made every later
  # run time out too (15 hours on 2026-12-08). Kill it and say so.
  if [[ "$status" == "running" ]]; then
    log "$component exceeded the gate budget; killing the container"
    docker kill "$name" >/dev/null 2>&1 || true
    sleep 2
    status="$(docker inspect -f '{{.State.Status}}' "$name" 2>/dev/null || echo missing)"
  fi
  code="$(docker inspect -f '{{.State.ExitCode}}' "$name" 2>/dev/null || echo 1)"
  log "$component status=$status exit=$code"
  [[ "$status" == exited && "$code" == 0 ]]
}

if [[ ! -f "$OUT/frontend.json" ]]; then
  run_component frontend
  wait_component frontend || { log "frontend gate failed for $SHORT"; exit 1; }
fi

# The two interpreters are independent; run them together so one cron tick fits
# the budget. Each container is capped at 6 GB, checked against real headroom.
available_mb="$(awk '/MemAvailable:/{print int($2/1024)}' /proc/meminfo)"
# Two 6 GB interpreters plus the running app exceed this host once the page
# cache is counted; running them together drove the box into swap and turned
# a 22-minute suite into a 3-hour one (2026-12-08). Sequentially is slower on
# paper and far faster in practice.
if (( available_mb < 18000 )); then
  log "only ${available_mb} MB available; gating the interpreters sequentially"
  for component in backend-3.12 backend-3.13; do
    [[ -f "$OUT/$component.json" ]] && continue
    run_component "$component"
    wait_component "$component" || { log "$component gate failed for $SHORT"; exit 1; }
  done
else
  run_component backend-3.12
  run_component backend-3.13
  failed=0
  wait_component backend-3.12 || failed=1
  wait_component backend-3.13 || failed=1
  (( failed == 0 )) || { log "backend gate failed for $SHORT"; exit 1; }
fi

for component in frontend backend-3.12 backend-3.13; do
  [[ -f "$OUT/$component.json" ]] || { log "$component receipt missing; not publishing"; exit 1; }
done

beat publish_receipts
mkdir -p "$RECEIPTS"
cp -a "$OUT/." "$RECEIPTS/"
# Hygiene: the debris this run just created. Stopped gate containers, the build
# cache the build regenerated, and release bundles past the documented keep-5.
# Without this, three deploys quietly refill 2 GB of cache and drift the bundle
# count from 5 to 8 -- hygiene that depends on someone remembering decays.
docker ps -aq --filter "name=sau-gates-${SHORT}-" --filter status=exited 2>/dev/null \
  | xargs -r docker rm -f >/dev/null 2>&1 || true
docker buildx prune -f --builder sau-release >/dev/null 2>&1 || true
ls -1dt "$ROOT/backups/releases"/*/ 2>/dev/null | tail -n +6 | xargs -r rm -rf
log "post-gate cleanup done (gate containers, build cache, bundle retention)"

log "receipts ready for $SHORT; ci-watch will deploy on its next tick"
OUTCOME=success
