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
#   --service-token=<name>
#                   generate YTLITE_SERVICE_TOKENS=<name>:<64-hex> in the target
#                   .env ONLY if that key is absent or empty (never rotates,
#                   never prints the value). Without this flag an existing token
#                   is preserved and a missing one leaves /api/audio/* at 503.
#   --service-ip-allowlist=<ip/cidr,...>
#                   pin YTLITE_SERVICE_IP_ALLOWLIST in the target .env
#                   ("--service-ip-allowlist=" clears it). Omitted: unchanged.
#
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET="${1:-}"; shift || true
BUILD=1 ALLOW_DIRTY=0 RUN_TESTS=1
SERVICE_TOKEN_NAME="" SERVICE_IP_ALLOWLIST="" SET_SERVICE_IP_ALLOWLIST=0
for arg in "$@"; do
  case "${arg}" in
    --no-build)    BUILD=0 ;;
    --allow-dirty) ALLOW_DIRTY=1 ;;
    --skip-tests)  RUN_TESTS=0 ;;
    --service-token=*) SERVICE_TOKEN_NAME="${arg#*=}" ;;
    --service-ip-allowlist=*) SERVICE_IP_ALLOWLIST="${arg#*=}"; SET_SERVICE_IP_ALLOWLIST=1 ;;
    *) echo "unknown flag: ${arg}" >&2; exit 2 ;;
  esac
done
if [[ -n "${SERVICE_TOKEN_NAME}" && ! "${SERVICE_TOKEN_NAME}" =~ ^[A-Za-z0-9_-]{1,32}$ ]]; then
  echo "--service-token name must match [A-Za-z0-9_-]{1,32}" >&2; exit 2
fi
if [[ "${SET_SERVICE_IP_ALLOWLIST}" == 1 && ! "${SERVICE_IP_ALLOWLIST}" =~ ^[0-9A-Fa-f.:/,]*$ ]]; then
  echo "--service-ip-allowlist must be comma-separated IPs/CIDRs" >&2; exit 2
fi

# Service audio API env (YTLITE_SERVICE_TOKENS / YTLITE_SERVICE_IP_ALLOWLIST),
# run inside the target state dir (remote for production, local for staging).
# The token value is generated and appended on the target only; it is never
# echoed, logged or copied anywhere else.
service_env_script() {
  local s="cd '$1'"
  if [[ "${SET_SERVICE_IP_ALLOWLIST}" == 1 ]]; then
    s+=" && { grep -q '^YTLITE_SERVICE_IP_ALLOWLIST=' .env && sed -i 's|^YTLITE_SERVICE_IP_ALLOWLIST=.*|YTLITE_SERVICE_IP_ALLOWLIST=${SERVICE_IP_ALLOWLIST}|' .env || echo 'YTLITE_SERVICE_IP_ALLOWLIST=${SERVICE_IP_ALLOWLIST}' >> .env; }"
    s+=" && echo 'pinned YTLITE_SERVICE_IP_ALLOWLIST=${SERVICE_IP_ALLOWLIST}'"
  fi
  s+=" && if grep -q '^YTLITE_SERVICE_TOKENS=.' .env; then"
  s+="      echo \"preserved existing YTLITE_SERVICE_TOKENS (\$(grep '^YTLITE_SERVICE_TOKENS=' .env | cut -d= -f2- | tr ',' '\\n' | grep -c .) entries)\";"
  if [[ -n "${SERVICE_TOKEN_NAME}" ]]; then
    s+="    else k=\"\$(openssl rand -hex 32)\" && printf '%s' \"\$k\" | grep -Eqx '[0-9a-f]{64}'"
    s+="      || { echo 'ERROR: openssl did not produce a 64-hex service token; .env unchanged' >&2; exit 1; };"
    s+="      sed -i '/^YTLITE_SERVICE_TOKENS=/d' .env"
    s+="      && printf 'YTLITE_SERVICE_TOKENS=%s:%s\\n' '${SERVICE_TOKEN_NAME}' \"\$k\" >> .env"
    s+="      && echo 'generated YTLITE_SERVICE_TOKENS entry for ${SERVICE_TOKEN_NAME} (value not shown)';"
  else
    s+="    else echo 'YTLITE_SERVICE_TOKENS not set: /api/audio/* will answer 503 (use --service-token=<name>)';"
  fi
  s+="    fi && chmod 600 .env"
  printf '%s' "${s}"
}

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
    LISTEN_PORT=1214
    INVIDIOUS_PORT=1215
    POSTGRES_PORT=1216
    BASE_PATH="/ytlite"
    TAG="${YTLITE_IMAGE_TAG:-${GIT_SHA}${DIRTY}-staging}"
    ;;
  production)
    REMOTE="${YTLITE_DEPLOY_HOST:-dockerlab}"
    STATE_DIR="/opt/ytlite"
    INSTANCE="ytlite"
    LISTEN_PORT=1214
    INVIDIOUS_PORT=1215
    POSTGRES_PORT=1216
    BASE_PATH="/ytlite"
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
  python3 -m py_compile "${REPO_DIR}/webbox/src/middleware/main.py" \
    "${REPO_DIR}/webbox/src/middleware/audio_api.py" \
    "${REPO_DIR}/ytlite_core"/*.py || die "syntax check failed"
fi

if (( BUILD )); then
  log "building ${IMAGE}"
  DOCKER_BUILDKIT=1 docker build \
    -f "${REPO_DIR}/webbox/BUILD/middleware/Dockerfile" \
    -t "${IMAGE}" "${REPO_DIR}"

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
    # Never carry the staging session key to production; prod generates its own.
    run "sed -i '/^SESSION_SECRET_KEY=/d' ${STATE_DIR}/.env && chmod 600 ${STATE_DIR}/.env"
  fi

  # Pin environment configuration in remote .env
  run "cd ${STATE_DIR} \
    && grep -q '^YTLITE_IMAGE=' .env && sed -i 's|^YTLITE_IMAGE=.*|YTLITE_IMAGE=${IMAGE}|' .env || echo 'YTLITE_IMAGE=${IMAGE}' >> .env \
    && grep -q '^YTLITE_INSTANCE=' .env || echo 'YTLITE_INSTANCE=${INSTANCE}' >> .env \
    && grep -q '^LISTEN_PORT=' .env || echo 'LISTEN_PORT=${LISTEN_PORT}' >> .env \
    && grep -q '^INVIDIOUS_PORT=' .env || echo 'INVIDIOUS_PORT=${INVIDIOUS_PORT}' >> .env \
    && grep -q '^POSTGRES_PORT=' .env || echo 'POSTGRES_PORT=${POSTGRES_PORT}' >> .env \
    && sed -i '/^ROOT_PATH=/d' .env \
    && grep -q '^SUBPATH_PREFIX=' .env && sed -i 's|^SUBPATH_PREFIX=.*|SUBPATH_PREFIX=${BASE_PATH}|' .env || echo 'SUBPATH_PREFIX=${BASE_PATH}' >> .env \
    && grep -q '^USER_DB_DIR=' .env || echo 'USER_DB_DIR=/opt/ytlite_v3/user_db' >> .env \
    && grep -q '^POSTGRES_DATA_DIR=' .env || echo 'POSTGRES_DATA_DIR=/opt/ytlite_v3/postgres_data' >> .env \
    && grep -q '^DOWNLOADS_DIR=' .env || echo 'DOWNLOADS_DIR=/mnt/nas/ytlite/downloads' >> .env \
    && grep -q '^OAUTH_ALLOWED_BASE_URLS=' .env && sed -i 's|^OAUTH_ALLOWED_BASE_URLS=.*|OAUTH_ALLOWED_BASE_URLS=https://ytlite.sob.com.tw|' .env || echo 'OAUTH_ALLOWED_BASE_URLS=https://ytlite.sob.com.tw' >> .env \
    && grep -q '^SHARED_GAUTH_BASE_URLS=' .env && sed -i 's|^SHARED_GAUTH_BASE_URLS=.*|SHARED_GAUTH_BASE_URLS=https://cms.thesmart.cc${BASE_PATH}|' .env || echo 'SHARED_GAUTH_BASE_URLS=https://cms.thesmart.cc${BASE_PATH}' >> .env"

  # Session signing key: generated on the remote host only if absent, never
  # printed or copied off it. Rotating it invalidates every existing session.
  run "cd ${STATE_DIR} \
    && if ! grep -q '^SESSION_SECRET_KEY=.' .env; then \
         k=\"\$(openssl rand -hex 32)\" && printf '%s' \"\$k\" | grep -Eqx '[0-9a-f]{64}' \
           || { echo 'ERROR: openssl did not produce a 64-hex SESSION_SECRET_KEY; .env unchanged' >&2; exit 1; }; \
         printf 'SESSION_SECRET_KEY=%s\n' \"\$k\" >> .env && echo 'generated SESSION_SECRET_KEY'; \
       fi \
    && chmod 600 .env"

  # Service audio API token / IP allowlist (see flags at the top).
  run "$(service_env_script "${STATE_DIR}")"

  # Initial data migration check (if remote user_db is empty). client_secret*.json
  # (incl. client_secret_cms.json) is excluded: the WSL copy is the Thesmart
  # client, and both client files are set up below, after this migration, from
  # files kept on dockerlab.
  if ! run "test -f /opt/ytlite_v3/user_db/ai_studio.sqlite3" && [[ -d "/opt/ytlite_v3/user_db" ]]; then
    log "migrating local SSD state to ${REMOTE}:/opt/ytlite_v3/user_db via tar stream"
    sudo tar -C /opt/ytlite_v3/user_db -czf - --exclude='downloads/*' --exclude='client_secret*.json' . | ssh "${REMOTE}" 'tar -C /opt/ytlite_v3/user_db -xzf -' || true
  fi

  # cms entry refresh client: the shared gauth.json token was issued by the
  # Thesmart client, so it is refreshed with that client, kept as the fixed-name
  # client_secret_cms.json. Must run BEFORE the Project-Raw restore below
  # overwrites client_secret.json. Sourced on the remote only (never via WSL,
  # never printed): current client_secret.json if it is Thesmart, else the
  # newest client_secret.json.bak_thesmart_*, else fail. Idempotent.
  CMS_CLIENT_ID="365331730319-nsn324jfgc9m19bpq88kj3p9920bul9h"
  run "cd /opt/ytlite_v3/user_db \
    && cid() { python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print((d.get(\"web\") or d.get(\"installed\") or {}).get(\"client_id\", \"\"))' \"\$1\"; } \
    && case \"\$(cid client_secret_cms.json 2>/dev/null)\" in \
         ${CMS_CLIENT_ID}*) echo 'client_secret_cms.json already holds the Thesmart client' ;; \
         *) src=''; \
            case \"\$(cid client_secret.json 2>/dev/null)\" in ${CMS_CLIENT_ID}*) src=client_secret.json ;; esac; \
            if test -z \"\$src\"; then \
              for f in \$(ls -1t client_secret.json.bak_thesmart_* 2>/dev/null); do \
                case \"\$(cid \"\$f\" 2>/dev/null)\" in ${CMS_CLIENT_ID}*) src=\"\$f\"; break ;; esac; \
              done; \
            fi; \
            test -n \"\$src\" \\
              || { echo 'ERROR: no Thesmart client (client_secret.json or .bak_thesmart_*) to create client_secret_cms.json' >&2; exit 1; }; \
            cp -p \"\$src\" client_secret_cms.json && chmod 600 client_secret_cms.json \\
              && echo \"created client_secret_cms.json from \$src\" ;; \
       esac"

  # OAuth client: ytlite.sob.com.tw uses its own Project-Raw client
  # (redirect https://ytlite.sob.com.tw/oauth2callback). Restored on the remote
  # from the kept backup; the secret never leaves dockerlab and is never printed.
  # Idempotent: skipped once client_secret.json already holds that client.
  SOB_CLIENT_ID="134400565981-4q4umuvvct9obp4gd728c231c10jv9no"
  run "cd /opt/ytlite_v3/user_db \
    && cid() { python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print((d.get(\"web\") or d.get(\"installed\") or {}).get(\"client_id\", \"\"))' \"\$1\"; } \
    && case \"\$(cid client_secret.json 2>/dev/null)\" in \
         ${SOB_CLIENT_ID}*) echo 'client_secret.json already holds the Project-Raw client' ;; \
         *) test -f client_secret.json.bak_sob_com_tw \
              || { echo 'ERROR: client_secret.json.bak_sob_com_tw missing; cannot restore Project-Raw client' >&2; exit 1; }; \
            case \"\$(cid client_secret.json.bak_sob_com_tw)\" in ${SOB_CLIENT_ID}*) ;; \
              *) echo 'ERROR: client_secret.json.bak_sob_com_tw is not the Project-Raw client' >&2; exit 1 ;; esac; \
            if test -f client_secret.json; then cp -p client_secret.json \"client_secret.json.bak_thesmart_\$(date +%Y%m%d-%H%M%S)\"; fi; \
            cp -p client_secret.json.bak_sob_com_tw client_secret.json \
              && echo 'restored Project-Raw client_secret.json (previous kept as .bak_thesmart_*)' ;; \
       esac"

  # Sync platform gauth credentials into user_db on EVERY deploy; used only by
  # the cms.thesmart.cc/ytlite entry (SHARED_GAUTH_BASE_URLS). The local opencode
  # gauth.json is the SSOT (kept refreshed by opencode); the prod copy is
  # read-only to ytlite and never written back.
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

  log "waiting for health check on ${REMOTE}:${LISTEN_PORT}/healthz"
  HEALTHY=0
  for _ in $(seq 1 30); do
    if curl -fsS "http://${REMOTE}:${LISTEN_PORT}/healthz" >/dev/null 2>&1; then
      HEALTHY=1
      break
    fi
    sleep 1
  done

  if (( HEALTHY == 0 )); then
    die "health check failed on http://${REMOTE}:${LISTEN_PORT}/healthz"
  fi
  log "FastAPI health check passed!"

  log "verifying Invidious on port ${INVIDIOUS_PORT}"
  curl -fsS "http://${REMOTE}:${INVIDIOUS_PORT}/" >/dev/null 2>&1 && log "Invidious responding OK!" || warn "Invidious starting up..."

  # Two public entries on this one container:
  #   https://ytlite.sob.com.tw/      NAS reverse proxy -> 192.168.100.141:1214, root path
  #   https://cms.thesmart.cc/ytlite/ opencode gateway route below (prefix kept)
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
  log "Public (own login): https://ytlite.sob.com.tw/"
  log "Public (cms platform auth): https://cms.thesmart.cc${BASE_PATH}/"
  log "FastAPI: http://${PROD_HOST_IP}:${LISTEN_PORT}/"
  log "Invidious: http://${PROD_HOST_IP}:${INVIDIOUS_PORT}/"
  log "PostgreSQL: ${PROD_HOST_IP}:${POSTGRES_PORT}"
  log "Gateway Proxy: http://127.0.0.1:1080${BASE_PATH}/"
else
  # Staging (WSL)
  log "deploying to staging locally"
  cd "${STATE_DIR}"
  grep -q '^YTLITE_IMAGE=' .env && sed -i 's|^YTLITE_IMAGE=.*|YTLITE_IMAGE=${IMAGE}|' .env || echo 'YTLITE_IMAGE=${IMAGE}' >> .env
  # Staging session signing key: generated locally, only if absent, never
  # printed. Independent of the production key (which lives only on the remote).
  if ! grep -q '^SESSION_SECRET_KEY=.' .env; then
    new_key="$(openssl rand -hex 32)" || die "openssl rand failed; ${STATE_DIR}/.env unchanged"
    [[ "${new_key}" =~ ^[0-9a-f]{64}$ ]] || die "openssl did not produce a 64-hex SESSION_SECRET_KEY; ${STATE_DIR}/.env unchanged"
    printf 'SESSION_SECRET_KEY=%s\n' "${new_key}" >> .env
    unset new_key
    log "generated staging SESSION_SECRET_KEY in ${STATE_DIR}/.env"
  fi
  chmod 600 .env
  # Service audio API token / IP allowlist (see flags at the top).
  bash -c "$(service_env_script "${STATE_DIR}")"
  docker compose -f docker-compose.yml up -d --remove-orphans
  docker compose ps

  log "waiting for health check on http://127.0.0.1:${LISTEN_PORT}/healthz"
  for _ in $(seq 1 20); do
    if curl -fsS "http://127.0.0.1:${LISTEN_PORT}/healthz" >/dev/null 2>&1; then
      break
    fi
    sleep 1
  done

  # Staging serves root (own login, allowlisted for localhost:1214 /
  # 127.0.0.1:1214) and the ${BASE_PATH} gateway entry, like production.
  CTL_SOCK="/run/opencode-gateway/ctl.sock"
  if [[ -S "${CTL_SOCK}" ]]; then
    echo '{"action":"remove","prefix":"'"${BASE_PATH}"'"}' | socat - "UNIX-CONNECT:${CTL_SOCK}" >/dev/null 2>&1 || true
    echo '{"action":"publish","prefix":"'"${BASE_PATH}"'","host":"127.0.0.1","port":'"${LISTEN_PORT}"',"auth":0}' | socat - "UNIX-CONNECT:${CTL_SOCK}" >/dev/null 2>&1 || true
  fi
  log "staging live: http://127.0.0.1:${LISTEN_PORT}/ and http://127.0.0.1:${LISTEN_PORT}${BASE_PATH}/"
fi
