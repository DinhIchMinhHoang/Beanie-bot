#!/usr/bin/env bash
# Runs ON the server, in the compose dir (~/beanie):  bash scripts/deploy.sh <tag|rollback> [sha256:<digest>]
# Pull-only (never builds). Downtime of a few seconds is by design: one bot token = one gateway
# session, so the old container is stopped before the new one starts.
# BOT_TAG reaches compose through the process environment (beats .env for ${BOT_TAG} interpolation),
# so .env is never edited and never printed. The tag in use is recorded in .deploy_state.
# CI starts it detached (setsid nohup) and polls deploy.result (OK|FAILED <tag>); SSH drops are harmless.
# Env: SKIP_BACKUP=1 skips the pre-deploy backup. HEALTH_TIMEOUT (default 150 s).
# Rehearsal only: DEPLOY_DIR=<dir> runs in that dir (compose project = dir name); DEPLOY_SKIP_PULL=1 uses the local image.
set -Eeuo pipefail
trap '' HUP PIPE

REPO="ghcr.io/dinhichminhhoang/beanie-bot"
TAG_RE='^[A-Za-z0-9._-]{1,128}$'
DIGEST_RE='^sha256:[a-f0-9]{64}$'
STATE=".deploy_state"
RESULT="deploy.result"
LOG="deploy.log"
LOCK=".deploy.lock"
INCOMING=".incoming"
COMPOSE_PREV=".compose.prev"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-150}"
KEEP_OTHERS=1

# Plain >> to the log, stderr best effort: a dead stderr (SSH gone) must never abort the deploy.
log() {
  local line
  line="$(date -u +%FT%TZ) $*"
  printf '%s\n' "$line" >> "$LOG" 2>/dev/null || true
  { printf '%s\n' "$line" >&2; } 2>/dev/null || true
}
die() { log "ERROR: $*"; exit 1; }

valid_tag() { [[ "$1" =~ $TAG_RE ]]; }
valid_digest() { [[ "$1" =~ $DIGEST_RE ]]; }

bot_cid() { docker compose ps -aq bot 2>/dev/null | head -n1; }

bot_running() {
  local cid
  cid="$(bot_cid || true)"
  [[ -n "$cid" && "$(docker inspect -f '{{.State.Running}}' "$cid" 2>/dev/null || true)" == "true" ]]
}

log_state() {
  local cid st="none"
  cid="$(bot_cid || true)"
  [[ -z "$cid" ]] || st="$(docker inspect -f '{{.State.Status}}' "$cid" 2>/dev/null || echo unknown)"
  log "final state: bot=$st current=${CURRENT_TAG:-none} target=${TAG:-none}"
}

write_state() { # tmp + mv: a crash never leaves a half-written state file
  printf 'PREVIOUS_TAG=%s\nCURRENT_TAG=%s\n' "$1" "$2" > "$STATE.tmp" && mv -f "$STATE.tmp" "$STATE"
}

write_result() { # $1 = OK|FAILED
  RESULT_DONE=1
  printf '%s %s\n' "$1" "${TAG:-${ARG:-unknown}}" > "$RESULT.tmp" && mv -f "$RESULT.tmp" "$RESULT"
}

restore_compose() {
  [[ "${COMPOSE_SWAPPED:-0}" == "1" && -f "$COMPOSE_PREV" ]] || return 0
  cp -f "$COMPOSE_PREV" docker-compose.yml && log "restored previous docker-compose.yml"
}

# Last-resort handler: log the final state and, once, bring the old bot back if it is down.
on_exit() {
  local rc=$?
  trap - EXIT ERR
  (( rc != 0 )) || return 0
  log "EXIT rc=$rc"
  if [[ "${STARTED:-0}" == "1" && "${RECOVERY_TRIED:-0}" != "1" && -n "${CURRENT_TAG:-}" ]] && ! bot_running; then
    RECOVERY_TRIED=1
    restore_compose || true
    log "bot not running, trying to start $CURRENT_TAG once"
    BOT_TAG="$CURRENT_TAG" docker compose up -d --no-deps bot >/dev/null 2>&1 || log "WARN: last-resort start of $CURRENT_TAG failed"
  fi
  log_state
  [[ "${RESULT_DONE:-0}" == "1" ]] || write_result FAILED || true
}

wait_healthy() { # $1 = timeout seconds; 0 = healthy
  local waited=0 cid status state restarts
  while (( waited < $1 )); do
    cid="$(bot_cid || true)"
    if [[ -n "$cid" ]]; then
      state="$(docker inspect -f '{{.State.Status}}' "$cid" 2>/dev/null || echo gone)"
      status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid" 2>/dev/null || echo none)"
      [[ "$status" == "healthy" ]] && return 0
      [[ "$state" == "exited" || "$state" == "dead" || "$state" == "restarting" ]] && return 1
      # restart: unless-stopped turns a crash into a restart loop that never shows "exited"
      restarts="$(docker inspect -f '{{.RestartCount}}' "$cid" 2>/dev/null || echo 0)"
      (( ${restarts:-0} == 0 )) || return 1
    fi
    sleep 3; waited=$((waited + 3))
  done
  return 1
}

# Explicit return codes: set -e is off inside functions used in `if`, so every step needs `|| return 1`.
switch_to() { # $1 = tag
  export BOT_TAG="$1"
  docker compose stop -t 40 bot || return 1
  docker compose up -d --no-deps garage || return 1
  docker compose up -d --no-deps bot || return 1
}

do_rollback() {
  RECOVERY_TRIED=1
  restore_compose || true
  if [[ -z "${CURRENT_TAG:-}" || "$CURRENT_TAG" == "$TAG" ]]; then
    log "no previous tag to roll back to"
    return 1
  fi
  if switch_to "$CURRENT_TAG" && wait_healthy "$HEALTH_TIMEOUT"; then
    log "rollback to $CURRENT_TAG result=OK"
    return 0
  fi
  log "rollback to $CURRENT_TAG result=FAILED"
  return 1
}

switch_and_verify() { # 0 = new tag healthy; 1 = failed (rollback attempted)
  if switch_to "$TAG" && wait_healthy "$HEALTH_TIMEOUT"; then
    log "tag=$TAG result=OK"
    return 0
  fi
  log "tag=$TAG result=UNHEALTHY, rolling back to ${CURRENT_TAG:-none}"
  docker compose logs --tail 40 bot >&2 || true
  do_rollback || log "ROLLBACK FAILED, manual action needed"
  log_state
  return 1
}

apply_incoming() { # after preflight, before switch
  [[ -d "$INCOMING" ]] || return 0
  if [[ -f "$INCOMING/docker-compose.yml" ]]; then
    [[ ! -f docker-compose.yml ]] || cp -f docker-compose.yml "$COMPOSE_PREV"
    mv -f "$INCOMING/docker-compose.yml" docker-compose.yml
    COMPOSE_SWAPPED=1
  fi
  mkdir -p docker/garage
  local f
  for f in garage.toml init.sh; do
    [[ ! -f "$INCOMING/docker/garage/$f" ]] || mv -f "$INCOMING/docker/garage/$f" "docker/garage/$f"
  done
}

prune_images() { # keep current + previous + KEEP_OTHERS newest other image IDs (not tags)
  local lines id t prot=" " seen=" " others=0
  lines="$(docker images "$REPO" --format '{{.ID}} {{.Tag}}')" || return 1
  while read -r id t; do
    [[ "$t" != "$TAG" && "$t" != "${PREVIOUS_TAG:-}" ]] || prot+="$id "
  done <<<"$lines"
  while read -r id t; do
    [[ -n "$id" && "$prot" != *" $id "* ]] || continue
    if [[ "$seen" != *" $id "* ]]; then seen+="$id "; others=$((others + 1)); fi
    if (( others > KEEP_OTHERS )) && valid_tag "$t"; then
      docker rmi "$REPO:$t" >/dev/null 2>&1 || true
    fi
  done <<<"$lines"
}

do_backup() {
  if [[ "$ARG" == "rollback" || "${SKIP_BACKUP:-}" == "1" ]]; then
    log "backup skipped (rollback or SKIP_BACKUP=1)"; return 0
  fi
  bot_running || return 0
  local s3_on=0
  grep -q '^S3_ENDPOINT=.\+' .env && s3_on=1
  if ! timeout 120 docker compose exec -T bot test -f scripts/backup_now.py; then
    if [[ ! -f "$STATE" ]]; then
      log "WARN: scripts/backup_now.py missing in the running image, first deploy: NO BACKUP AVAILABLE, continuing"
      return 0
    fi
    log "tag=$TAG result=BACKUP_FAILED (backup script missing or exec failed)"
    die "backup unavailable on a non-first deploy; deploy aborted"
  fi
  if ! timeout 120 docker compose exec -T bot python scripts/backup_now.py; then
    if (( s3_on )); then
      log "tag=$TAG result=BACKUP_FAILED"
      die "backup failed with S3 configured; deploy aborted"
    fi
    log "WARN: backup failed, S3 not configured, continuing"
  fi
}

pull_image() {
  if [[ "${DEPLOY_SKIP_PULL:-}" == "1" ]]; then
    log "DEPLOY_SKIP_PULL=1: using local image $REPO:$TAG"
    docker image inspect "$REPO:$TAG" >/dev/null 2>&1
    return
  fi
  if [[ -n "$DIGEST" ]]; then
    docker pull "$REPO@$DIGEST" >/dev/null && docker tag "$REPO@$DIGEST" "$REPO:$TAG"
  else
    docker pull "$REPO:$TAG" >/dev/null
  fi
}

preflight() {
  local cf=(--project-directory . )
  [[ -f "$INCOMING/docker-compose.yml" ]] && cf+=(-f "$INCOMING/docker-compose.yml")
  if ! docker run --rm --network none --read-only --tmpfs /tmp:size=64m \
      --tmpfs /app/data:uid=10001,gid=10001,size=64m \
      --cap-drop ALL --security-opt no-new-privileges:true --user 10001:10001 \
      --memory 384m --pids-limit 256 \
      --env-file .env -e BEANIE_BASE_DIR=/app -e S3_ENDPOINT= \
      "$REPO:$TAG" python main.py --check 2>&1 | tail -n 20 >&2; then
    log "tag=$TAG result=PREFLIGHT_FAILED (old bot untouched)"
    die "pre-flight 'main.py --check' failed; deploy aborted"
  fi
  BOT_TAG="$TAG" docker compose "${cf[@]}" config -q 2>&1 | tail -n 20 >&2 \
    || die "docker compose config failed for the new compose file; old bot untouched"
  if ! docker compose "${cf[@]}" pull garage 2>&1 | tail -n 5 >&2; then
    local img
    img="$(docker compose "${cf[@]}" config --images 2>/dev/null | grep -i garage | head -n1 || true)"
    if [[ -n "$img" ]] && docker image inspect "$img" >/dev/null 2>&1; then
      log "WARN: garage pull failed, using local image $img"
    else
      die "garage pull failed and no local garage image"
    fi
  fi
}

main() {
  [[ -z "${DEPLOY_DIR:-}" ]] || cd "$DEPLOY_DIR" || { echo "bad DEPLOY_DIR" >&2; exit 1; }
  ARG="${1:-}"
  DIGEST="${2:-${DEPLOY_DIGEST:-}}"
  [[ -n "$ARG" ]] || die "usage: deploy.sh <tag|rollback> [sha256:digest]"
  [[ -z "$DIGEST" ]] || valid_digest "$DIGEST" || die "invalid digest"
  [[ "$ARG" != "rollback" ]] || DIGEST=""

  if command -v flock >/dev/null 2>&1; then
    exec 9>"$LOCK"
    flock -n 9 || die "another deploy is running (lock $LOCK held)"
  else
    log "WARN: flock not found, running without lock"
  fi
  rm -f "$RESULT" "$RESULT.tmp"
  STARTED=0; RESULT_DONE=0; RECOVERY_TRIED=0; COMPOSE_SWAPPED=0; TAG=""
  trap on_exit EXIT
  trap 'log "ERR line $LINENO rc=$?"' ERR

  CURRENT_TAG=""; PREVIOUS_TAG=""
  if [[ -f "$STATE" ]]; then
    # Parse by key instead of sourcing: the file is data, not code.
    CURRENT_TAG="$(sed -n 's/^CURRENT_TAG=//p' "$STATE" | head -n1)"
    PREVIOUS_TAG="$(sed -n 's/^PREVIOUS_TAG=//p' "$STATE" | head -n1)"
  fi
  if [[ -z "$CURRENT_TAG" ]]; then
    local cid img
    cid="$(bot_cid || true)"
    if [[ -n "$cid" ]]; then
      img="$(docker inspect -f '{{.Config.Image}}' "$cid" 2>/dev/null || true)"
      CURRENT_TAG="${img##*:}"
    fi
  fi
  [[ -z "$CURRENT_TAG" ]] || valid_tag "$CURRENT_TAG" || CURRENT_TAG=""
  [[ -z "$PREVIOUS_TAG" ]] || valid_tag "$PREVIOUS_TAG" || PREVIOUS_TAG=""

  if [[ "$ARG" == "rollback" ]]; then
    [[ -n "$PREVIOUS_TAG" ]] || die "no PREVIOUS_TAG recorded, cannot rollback"
    TAG="$PREVIOUS_TAG"
  else
    TAG="$ARG"
  fi
  valid_tag "$TAG" || die "invalid tag"

  # --- 1. preconditions
  [[ -f .env ]] || die ".env missing in $(pwd)"
  docker compose version >/dev/null 2>&1 || die "docker compose not available"
  local free_kb
  free_kb="$(df -Pk . | awk 'NR==2{print $4}')"
  (( free_kb >= 2097152 )) || die "less than 2 GB free disk"

  # --- idempotent: already current -> verify health only (never for the moving tag `latest`)
  if [[ "$TAG" == "$CURRENT_TAG" && "$ARG" != "rollback" && "$TAG" != "latest" ]]; then
    if wait_healthy 30; then log "tag=$TAG already current and healthy"; write_result OK; exit 0; fi
    log "tag=$TAG is current but NOT healthy, redeploying"
  fi

  # --- 2. pull (docker login done by the caller)
  log "deploy start tag=$TAG previous=${CURRENT_TAG:-none} digest=${DIGEST:-none}"
  pull_image || die "pull failed for $REPO:$TAG"

  # --- 3. pre-flight on a throwaway data dir; running bot untouched
  preflight

  # --- 4. backup (only if bot is running)
  do_backup

  # --- 5. new compose files go live only now, then switch + health + auto rollback
  STARTED=1
  apply_incoming
  if ! switch_and_verify; then
    write_result FAILED
    die "deploy of $TAG failed"
  fi

  # --- 6. record state, prune, summary
  if [[ "$CURRENT_TAG" != "$TAG" ]]; then
    PREVIOUS_TAG="$CURRENT_TAG"
  fi
  write_state "$PREVIOUS_TAG" "$TAG"
  prune_images || log "WARN: image prune failed (ignored)"
  log "summary: current=$TAG previous=${PREVIOUS_TAG:-none}"
  docker stats --no-stream --format 'bot: cpu={{.CPUPerc}} mem={{.MemUsage}}' "$(bot_cid)" || true
  write_result OK
}

# Sourcing (tests) defines the functions without running anything.
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then main "$@"; fi
