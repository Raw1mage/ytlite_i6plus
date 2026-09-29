#!/usr/bin/env bash
# Build the release image and deploy ytlite to staging or production.
#
#   bash scripts/deploy.sh staging                 # WSL local instance
#   bash scripts/deploy.sh production              # dockerlab (PVE CT 105, 192.168.100.141)
#
# Flags:
#   --no-build      reuse the image tag already present on the target
#   --allow-dirty   production only: deploy from an uncommitted working tree
#   --skip-tests    production only: skip pre-deploy sanity checks
#
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET="${1:-}"; shift || true
BUILD=1 ALLOW_DIRTY=0 RUN_TESTS=1
for arg in "$@"; do
  case "${arg}" in
    --no-build)    BUILD=0 ;;
    --allow-dirty) ALLOW_DIRTY=1 ;;
    --skip-tests)  RUN_TESTS=0 ;;
    *) echo "unknown flag: ${arg}" >&2; exit 2 ;;
  esac
done

log()  { printf '\033[0;36m[deploy:%s]\033[0m %s\n' "${TARGET}" "$*"; }
warn() { printf '\033[0;33m[deploy:%s]\033[0m %s\n' "${TARGET}" "$*"; }
die()  { printf '\033[0;31m[deploy:%s]\033[0m %s\n' "${TARGET}" "$*" >&2; exit 1; }

GIT_SHA="$(git -C "${REPO_DIR}" rev-parse --short HEAD 2>/dev/null || echo "latest")"
DIRTY=""
git -C "${REPO_DIR}" diff --quiet HEAD -- webbox BUILD src scripts 2>/dev/null || DIRTY="-dirty"

case "${TARGET}" in
  staging)
    REMOTE=""
    STATE_DIR="${REPO_DIR}/webbox"
    INSTANCE="ytlite"
    BASE_PATH="/ytlite"
    LISTEN_PORT=1214
    INVIDIOUS_PORT=1215
    POSTGRES_PORT=1216
    TAG="${YTLITE_IMAGE_TAG:-${GIT_SHA}${DIRTY}-staging}"
    ;;
  production)
    REMOTE="${YTLITE_DEPLOY_HOST:-dockerlab}"
    STATE_DIR="/opt/ytlite"
    INSTANCE="ytlite"
    BASE_PATH="/ytlite"
    LISTEN_PORT=1214
    INVIDIOUS_PORT=1215
    POSTGRES_PORT=1216
    TAG="${YTLITE_IMAGE_TAG:-${GIT_SHA}${DIRTY}}"
    if [[ -n "${DIRTY}" && "${ALLOW_DIRTY}" == 0 ]]; then
      die "working tree has uncommitted changes under webbox/ or BUILD/ — commit first (or --allow-dirty). Test on staging instead: scripts/deploy.sh staging"
    fi
    ;;
  start|stop|restart)
    REMOTE="${YTLITE_DEPLOY_HOST:-dockerlab}"
    ssh "${REMOTE}" "cd /opt/ytlite && docker compose ${TARGET}"
    exit 0
    ;;
  status)
    REMOTE="${YTLITE_DEPLOY_HOST:-dockerlab}"
    echo "=== Production (dockerlab: ${REMOTE}) ==="
    ssh "${REMOTE}" "cd /opt/ytlite && docker compose ps" 2>/dev/null || true
    echo "=== Gateway Route ==="
    cat /etc/opencode/web_routes.conf 2>/dev/null | grep ytlite || true
    exit 0
    ;;
  *)
    sed -n '2,12p' "$0"
    exit 2
    ;;
esac

IMAGE="ytlite-middleware:${TAG}"

run() { if [[ -n "${REMOTE}" ]]; then ssh "${REMOTE}" "$@"; else bash -c "$*"; fi; }
put() {
  local dst="${@: -1}"; local srcs=("${@:1:$#-1}")
  if [[ -n "${REMOTE}" ]]; then scp -qr "${srcs[@]}" "${REMOTE}:${dst}"
  else mkdir -p "$(dirname "${dst}")" && cp -r "${srcs[@]}" "${dst}"; fi
}

if [[ "${TARGET}" == production && "${RUN_TESTS}" == 1 ]]; then
  log "pre-deploy sanity check"
  python3 -m py_compile "${REPO_DIR}/webbox/src/middleware/main.py" || die "syntax check failed on main.py"
fi

if (( BUILD )); then
  log "building ${IMAGE}"
  DOCKER_BUILDKIT=1 docker build \
    -f "${REPO_DIR}/webbox/BUILD/middleware/Dockerfile" \
    -t "${IMAGE}" "${REPO_DIR}/webbox"

  if [[ -n "${REMOTE}" ]]; then
    log "shipping image to ${REMOTE}"
    docker save "${IMAGE}" | gzip -1 | ssh "${REMOTE}" 'gunzip | docker load'
  fi
fi

if [[ "${TARGET}" == production ]]; then
  log "ensuring remote storage directories and NFS linkage on ${REMOTE}"
  run "mkdir -p ${STATE_DIR}/sql /opt/ytlite_v3/user_db /opt/ytlite_v3/postgres_data /mnt/static/ytlite/downloads \
       && mkdir -p /mnt/nas \
       && ln -sfn /mnt/static/ytlite /mnt/nas/ytlite"

  log "syncing compose and config to ${REMOTE}:${STATE_DIR}"
  put "${REPO_DIR}/BUILD/compose.release.yaml" "${STATE_DIR}/docker-compose.yml"
  put "${REPO_DIR}/webbox/BUILD/invidious/config.yml" "${STATE_DIR}/config.yml"
  put "${REPO_DIR}/refs/invidious/config/sql/." "${STATE_DIR}/sql/"

  log "ensuring ${STATE_DIR}/.env on ${REMOTE}"
  if ! run "test -f ${STATE_DIR}/.env"; then
    log "initializing .env from local webbox/.env"
    put "${REPO_DIR}/webbox/.env" "${STATE_DIR}/.env"
    run "chmod 600 ${STATE_DIR}/.env"
  fi

  # Pin environment configuration in remote .env
  run "cd ${STATE_DIR} \
    && grep -q '^YTLITE_IMAGE=' .env && sed -i 's|^YTLITE_IMAGE=.*|YTLITE_IMAGE=${IMAGE}|' .env || echo 'YTLITE_IMAGE=${IMAGE}' >> .env \
    && grep -q '^YTLITE_INSTANCE=' .env || echo 'YTLITE_INSTANCE=${INSTANCE}' >> .env \
    && grep -q '^LISTEN_PORT=' .env || echo 'LISTEN_PORT=${LISTEN_PORT}' >> .env \
    && grep -q '^INVIDIOUS_PORT=' .env || echo 'INVIDIOUS_PORT=${INVIDIOUS_PORT}' >> .env \
    && grep -q '^POSTGRES_PORT=' .env || echo 'POSTGRES_PORT=${POSTGRES_PORT}' >> .env \
    && grep -q '^ROOT_PATH=' .env || echo 'ROOT_PATH=${BASE_PATH}' >> .env \
    && grep -q '^USER_DB_DIR=' .env || echo 'USER_DB_DIR=/opt/ytlite_v3/user_db' >> .env \
    && grep -q '^POSTGRES_DATA_DIR=' .env || echo 'POSTGRES_DATA_DIR=/opt/ytlite_v3/postgres_data' >> .env \
    && grep -q '^DOWNLOADS_DIR=' .env || echo 'DOWNLOADS_DIR=/mnt/nas/ytlite/downloads' >> .env"

  # Initial data migration check (if remote user_db is empty)
  if ! run "test -f /opt/ytlite_v3/user_db/ai_studio.sqlite3" && [[ -d "/opt/ytlite_v3/user_db" ]]; then
    log "migrating local SSD state to ${REMOTE}:/opt/ytlite_v3/user_db via tar stream"
    sudo tar -C /opt/ytlite_v3/user_db -czf - --exclude='downloads/*' . | ssh "${REMOTE}" 'tar -C /opt/ytlite_v3/user_db -xzf -' || true
  fi

  # Sync platform gauth credentials into user_db for SSO on EVERY deploy.
  # The local opencode gauth.json is the SSOT (kept refreshed by opencode);
  # the prod copy is read-only to ytlite and never written back, so an
  # unconditional overwrite cannot lose newer data. Sync-if-absent left prod
  # holding a refresh token past its 7-day Testing-mode lifetime
  # (BR_20260929_subscriptions-refresherror).
  if [[ -s "${HOME}/.config/opencode/gauth.json" ]]; then
    log "syncing opencode gauth.json to ${REMOTE}:/opt/ytlite_v3/user_db/gauth.json"
    scp -qp "${HOME}/.config/opencode/gauth.json" "${REMOTE}:/opt/ytlite_v3/user_db/gauth.json"
  fi

  # Check if initial downloads need to be moved to rawdb NAS
  if [[ -d "/opt/ytlite_v3/user_db/downloads" ]] && ! run "test -n \"\$(ls -A /mnt/nas/ytlite/downloads 2>/dev/null)\""; then
    log "syncing initial downloads to NAS /mnt/nas/ytlite/downloads via tar stream"
    sudo tar -C /opt/ytlite_v3/user_db/downloads -czf - . | ssh "${REMOTE}" 'tar -C /mnt/nas/ytlite/downloads -xzf -' || true
  fi

  log "starting services on ${REMOTE}"
  run "cd ${STATE_DIR} && docker compose up -d --remove-orphans && docker compose ps"

  log "waiting for health check on ${REMOTE}:${LISTEN_PORT}${BASE_PATH}/healthz"
  HEALTHY=0
  for _ in $(seq 1 30); do
    if curl -fsS "http://${REMOTE}:${LISTEN_PORT}${BASE_PATH}/healthz" >/dev/null 2>&1; then
      HEALTHY=1
      break
    fi
    sleep 1
  done

  if (( HEALTHY == 0 )); then
    die "health check failed on http://${REMOTE}:${LISTEN_PORT}${BASE_PATH}/healthz"
  fi
  log "FastAPI health check passed!"

  log "verifying Invidious on port ${INVIDIOUS_PORT}"
  curl -fsS "http://${REMOTE}:${INVIDIOUS_PORT}/" >/dev/null 2>&1 && log "Invidious responding OK!" || warn "Invidious starting up..."

  # Update Gateway Routing and web_registry.json
  log "updating gateway routing and web_registry.json"
  PROD_HOST_IP="192.168.100.141"
  REGISTRY_FILE="/home/pkcs12/.config/web_registry.json"
  [[ -f "${REGISTRY_FILE}" ]] || REGISTRY_FILE="${HOME}/.config/web_registry.json"
  CTL_SOCK="/run/opencode-gateway/ctl.sock"

  if [[ -f "${REGISTRY_FILE}" ]]; then
    tmp_reg="$(mktemp)"
    jq --arg host "${PROD_HOST_IP}" \
       --arg webctl "${REPO_DIR}/scripts/deploy.sh" \
       '(.entries[] | select(.entryName == "ytlite")) |= (.host = $host | .webctlPath = $webctl)' \
       "${REGISTRY_FILE}" > "${tmp_reg}" && mv "${tmp_reg}" "${REGISTRY_FILE}"
    log "updated web_registry.json host -> ${PROD_HOST_IP}, webctlPath -> ${REPO_DIR}/scripts/deploy.sh"
  fi

  if [[ -S "${CTL_SOCK}" ]]; then
    echo '{"action":"remove","prefix":"'"${BASE_PATH}"'"}' | socat - "UNIX-CONNECT:${CTL_SOCK}" >/dev/null 2>&1 || true
    resp="$(echo '{"action":"publish","prefix":"'"${BASE_PATH}"'","host":"'"${PROD_HOST_IP}"'","port":'"${LISTEN_PORT}"',"auth":0}' | socat - "UNIX-CONNECT:${CTL_SOCK}" 2>/dev/null || true)"
    log "gateway route updated: ${resp}"
  fi

  log "Deployment completed successfully!"
  log "FastAPI: http://${PROD_HOST_IP}:${LISTEN_PORT}${BASE_PATH}/"
  log "Invidious: http://${PROD_HOST_IP}:${INVIDIOUS_PORT}/"
  log "PostgreSQL: ${PROD_HOST_IP}:${POSTGRES_PORT}"
  log "Gateway Proxy: http://127.0.0.1:1080${BASE_PATH}/"
else
  # Staging (WSL)
  log "deploying to staging locally"
  cd "${STATE_DIR}"
  grep -q '^YTLITE_IMAGE=' .env && sed -i 's|^YTLITE_IMAGE=.*|YTLITE_IMAGE=${IMAGE}|' .env || echo 'YTLITE_IMAGE=${IMAGE}' >> .env
  docker compose -f docker-compose.yml up -d --remove-orphans
  docker compose ps

  log "waiting for health check on http://127.0.0.1:${LISTEN_PORT}${BASE_PATH}/healthz"
  for _ in $(seq 1 20); do
    if curl -fsS "http://127.0.0.1:${LISTEN_PORT}${BASE_PATH}/healthz" >/dev/null 2>&1; then
      break
    fi
    sleep 1
  done

  CTL_SOCK="/run/opencode-gateway/ctl.sock"
  if [[ -S "${CTL_SOCK}" ]]; then
    echo '{"action":"remove","prefix":"'"${BASE_PATH}"'"}' | socat - "UNIX-CONNECT:${CTL_SOCK}" >/dev/null 2>&1 || true
    echo '{"action":"publish","prefix":"'"${BASE_PATH}"'","host":"127.0.0.1","port":'"${LISTEN_PORT}"',"auth":0}' | socat - "UNIX-CONNECT:${CTL_SOCK}" >/dev/null 2>&1 || true
  fi
  log "staging live: http://127.0.0.1:${LISTEN_PORT}${BASE_PATH}/"
fi
