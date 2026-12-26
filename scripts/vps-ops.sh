#!/usr/bin/env bash
# Host controller only: fixed jobs execute in an immutable operations container.
set -euo pipefail
umask 077
CODE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOT="$(realpath -e "${SAU_VPS_ROOT:-$CODE_ROOT}")"
JOB="${1:?usage: vps-ops.sh JOB}"
[[ $# == 1 && "$(uname -s)" == Linux ]]
case "$JOB" in
  watcher|inbox-monitor|pipeline-monitor|inbox-archive|inbox-autopublish|vault-credentials|vault-llm-stt) ;;
  *) echo 'Unsupported operations job.' >&2; exit 2 ;;
esac
for tool in docker flock realpath; do command -v "$tool" >/dev/null; done
OPS="$ROOT/ops/container-jobs"
mkdir -p "$OPS/locks"
[[ ! -L "$OPS/locks" && ! -L "$OPS/locks/$JOB.lock" ]]
exec 9>>"$OPS/locks/$JOB.lock"
if ! flock -n 9; then echo "ops $JOB skipped: previous run still owns the lock"; exit 0; fi

# The operations overlay is layered on ONE exact runtime image, and every app
# deploy replaces that runtime. The previous code asserted the binding and
# exited when it drifted, so all five cron jobs failed *silently*: inbox intake
# died for 34 hours on 2026-11-27, and again on 2026-11-28 straight after a
# rollout. The overlay is now rebuilt from the running image under the job
# lock, so a stale pointer heals itself instead of stopping the pipeline.
LOG="$ROOT/logs/vps-ops.log"
ops_note() {
  printf '[%s] ops %s: %s\n' "$(date -u +%FT%TZ)" "$JOB" "$*" >>"$LOG" 2>/dev/null || true
}

# Several jobs mount $ROOT/.env read-only and read it as uid 1000. Anything
# that rewrites it as root - a root shell, a restore, "sudo -e" - leaves it
# root:600, and every one of those jobs then dies with PermissionError, which
# cron discards. That happened four times across 2026-11-28/29 and each time the
# whole ops chain stopped until someone happened to look.
#
# root:600 can never be intentional here: uid 1000 has to read the file for the
# pipeline to run at all. So repair it instead of only describing it, and record
# the repair - or an inability to perform it - in the job log.
if [[ -e "$ROOT/.env" && ! -r "$ROOT/.env" ]]; then
  ops_note ".env is not readable by uid $(id -u); repairing ownership"
  if sudo -n chown 1000:1000 "$ROOT/.env" 2>/dev/null \
     && sudo -n chmod 600 "$ROOT/.env" 2>/dev/null; then
    ops_note ".env ownership repaired to 1000:1000 600"
  else
    ops_note ".env could NOT be repaired; ops jobs will fail until: sudo chown 1000:1000 $ROOT/.env && sudo chmod 600 $ROOT/.env"
  fi
fi
ops_image() {
  local runtime worker recorded revision built
  runtime="$(docker inspect --format '{{.Image}}' social-auto-upload)"
  worker="$(docker inspect --format '{{.Image}}' social-auto-upload-worker)"
  # An operational overlay is bound to the existing production pair, not a
  # second publisher or an unapproved application/schema rollout.
  if [[ "$runtime" != "$worker" ]]; then
    ops_note "app and worker run different images ($runtime vs $worker)"
    return 1
  fi
  recorded=""
  if [[ -f "$OPS/image-id.txt" ]]; then recorded="$(cat "$OPS/image-id.txt")"; fi
  if [[ "$recorded" =~ ^sha256:[0-9a-f]{64}$ ]] \
     && docker image inspect "$recorded" >/dev/null 2>&1 \
     && [[ "$(docker image inspect --format '{{index .Config.Labels "io.sau.operations-tools"}}' "$recorded" 2>/dev/null)" == 1 ]] \
     && [[ "$(docker image inspect --format '{{index .Config.Labels "io.sau.runtime-image"}}' "$recorded" 2>/dev/null)" == "$runtime" ]]; then
    printf '%s\n' "$recorded"
    return 0
  fi
  "${SAU_RELEASE_PYTHON:-python3}" "$CODE_ROOT/scripts/ops_watchdog.py" "$ROOT" preflight 2>>"$LOG" || return 1
  ops_note "rebuilding overlay for runtime $runtime (recorded '${recorded:-none}')"
  # Build FROM the running image itself: a tag such as :latest may be a
  # different build of the same revision, which would make the label lie.
  docker tag "$runtime" sau-runtime:current
  revision="$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$runtime")"
  if ! DOCKER_BUILDKIT=1 docker build -f "$ROOT/Dockerfile.ops" \
        --build-arg SAU_RUNTIME_IMAGE=sau-runtime:current \
        --build-arg SAU_RUNTIME_ID="$runtime" \
        --build-arg SAU_OPS_REVISION="$revision" \
        -t sau-ops-tools:current "$ROOT" >>"$LOG" 2>&1; then
    ops_note "overlay rebuild FAILED for runtime $runtime"
    return 1
  fi
  built="$(docker image inspect --format '{{.Id}}' sau-ops-tools:current)"
  [[ "$built" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
  printf '%s\n' "$built" >"$OPS/image-id.txt"
  ops_note "overlay rebuilt: $built"
  printf '%s\n' "$built"
}

# Refuse to replay an orphaned container BEFORE touching images or the overlay:
# it is the cheapest check, and the refusal must not depend on an image being
# resolvable (a deploy can leave either in a bad state independently).
NAME="sau-ops-$JOB"
if docker container inspect "$NAME" >/dev/null 2>&1; then
  echo "Existing $NAME: reconcile the original container, do not replay." >&2
  exit 75
fi

IMAGE="$(ops_image)"
[[ "$IMAGE" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$(docker image inspect --format '{{index .Config.Labels "io.sau.operations-tools"}}' "$IMAGE")" == 1 ]]
MOUNTS=()
case "$JOB" in
  watcher|inbox-monitor|pipeline-monitor|inbox-archive|inbox-autopublish)
    MOUNTS+=(--mount "type=bind,src=$ROOT/ops/inbox,dst=/app/sau-inbox") ;;
esac
case "$JOB" in
  pipeline-monitor|inbox-archive|vault-credentials|vault-llm-stt|inbox-autopublish)
    MOUNTS+=(--mount "type=bind,src=$ROOT/.env,dst=/app/.env,readonly") ;;
esac
case "$JOB" in
  pipeline-monitor|inbox-archive|vault-credentials)
    MOUNTS+=(--mount "type=bind,src=$ROOT/conf.py,dst=/app/conf.py,readonly"
             --mount "type=bind,src=$ROOT/db,dst=/app/db"
             --mount "type=bind,src=$ROOT/logs,dst=/app/logs") ;;
esac
case "$JOB" in
  vault-credentials)
    MOUNTS+=(--mount "type=bind,src=$ROOT/cookies,dst=/app/cookies,readonly"
             --mount "type=bind,src=$ROOT/cookiesFile,dst=/app/cookiesFile,readonly") ;;
esac
case "$JOB" in
  watcher|inbox-archive) CONFIG="$OPS/config/drive" ;;
  vault-credentials|vault-llm-stt) CONFIG="$OPS/config/onedrive" ;;
  *) CONFIG="" ;;
esac
if [[ -n "$CONFIG" ]]; then
  [[ -f "$CONFIG/rclone.conf" && ! -L "$CONFIG" && ! -L "$CONFIG/rclone.conf" ]]
  # A dedicated parent is writable for rclone's atomic OAuth-token refresh.
  # It contains only the selected remote, never the operator's full config.
  MOUNTS+=(--mount "type=bind,src=$CONFIG,dst=/run/rclone")
fi
ARGS=("$JOB")
[[ "${SAU_OPS_CHECK_ONLY:-0}" != 1 ]] || ARGS+=(--check)
printf 'ops started job=%s image=%s at=%s\n' "$JOB" "$IMAGE" "$(date -u +%FT%TZ)"
set +e
docker run --rm --name "$NAME" --label io.sau.ops=cron --label "io.sau.job=$JOB" \
  --read-only --no-healthcheck --init --user 1000:1000 --pids-limit 128 --cpus 1 \
  --memory 1g --memory-swap 1g --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp:rw,nosuid,nodev,size=256m,mode=1777 \
  --network 1panel-network --add-host host.docker.internal:host-gateway \
  --log-driver local --log-opt max-size=10m --log-opt max-file=2 \
  "${MOUNTS[@]}" "$IMAGE" "${ARGS[@]}"
RC=$?
set -e
printf 'ops finished job=%s rc=%s image=%s at=%s\n' "$JOB" "$RC" "$IMAGE" "$(date -u +%FT%TZ)"
exit "$RC"
