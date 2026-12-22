#!/usr/bin/env bash
# rehearses a first deploy of the production stack on this computer, then checks it from the
# outside through the repository's own Nginx site over TLS. Nothing here contacts a real
# service, needs an account or touches DNS. Everything it starts it removes again, on success
# and on failure.
#
#   bash infra/scripts/rehearse-deploy.sh
#   REHEARSAL_KEEP=yes bash infra/scripts/rehearse-deploy.sh   leave the stack up to look at it,
#                                                               then run it with --down
#   bash infra/scripts/rehearse-deploy.sh --down               remove a stack that was kept
#   bash infra/scripts/rehearse-deploy.sh --static             no stack: only `docker compose config`
#                                                               with dummy values and `nginx -t` (for CI)
#
# it needs Docker, openssl, curl, git and bash 4 or later (render-cors.sh uses mapfile). macOS
# ships bash 3.2: install a newer one (brew install bash) and run the script with it.
#
# a full run refuses to start while anything of the phaemos-rehearsal project exists, so it never
# removes a stack that was kept or that another run is using. --static starts no stack and so
# neither checks for one nor removes one. The temporary folder is recorded in the checkout's own
# git folder. --down removes only a folder that this script made (owned by this account,
# named phaemos-rehearsal.*, holding its marker file). Every teardown then asks Docker what is
# left and fails if anything is.
#
# what it does:
#   1. copies backend/ and infra/ (the files git knows, as they are on disk) into a temporary
#      folder, so the deploy builds what is in this checkout and the real backend/.env is never
#      read or written
#   2. writes a backend/.env there with throwaway secrets made now (mode 600, removed at the end)
#   3. runs infra/scripts/deploy.sh from that copy as a first install, under the Compose project
#      phaemos-rehearsal: the database, the API login, the build, the schema job, the migrations
#      through infra/scripts/migrate.sh, the start, /status, the environment and the caller
#      address check, exactly as on a droplet
#   4. starts Nginx in a container with infra/nginx/api.phaemos.com.conf mounted unchanged, a
#      self-signed certificate for api.phaemos.com where Certbot would put one and the origins
#      file rendered by render-cors.sh. Then it runs `nginx -t`
#   5. checks over TLS (curl --resolve, never /etc/hosts) that /status is operational, /metrics
#      is refused, an unknown host name gets nothing, the security headers are sent, the body
#      limits answer 413 and plain HTTP redirects to HTTPS
#   6. runs post-launch-check.sh against the API side of the stack
#
# how the unchanged site file runs in a container: on the droplet Nginx runs on the host and
# proxies to 127.0.0.1:8000, the API's published port. In a container 127.0.0.1 is the container
# itself, so the main nginx.conf written here (the droplet uses Ubuntu's own) adds a stream
# forward from 127.0.0.1:8000 inside the Nginx container to the API on the stack's edge network.
# The site file, the certificate paths and the include path stay exactly as in the repository.
#
# ports on this computer: the API's 127.0.0.1:8000 (from the compose file) and Nginx on
# 127.0.0.1:${REHEARSAL_HTTPS_PORT:-8443} and 127.0.0.1:${REHEARSAL_HTTP_PORT:-8480}.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_REPO="$(cd "${HERE}/../.." && pwd)"
PROJECT="phaemos-rehearsal"
NGINX_CONTAINER="${PROJECT}-nginx"
NGINX_IMAGE="nginx:1.28-alpine@sha256:a8b39bd9cf0f83869a2162827a0caf6137ddf759d50a171451b335cecc87d236"
BACKEND_IMAGE="${PROJECT}-backend:local"
HTTPS_PORT="${REHEARSAL_HTTPS_PORT:-8443}"
HTTP_PORT="${REHEARSAL_HTTP_PORT:-8480}"
HOST="api.phaemos.com"
MARKER=".phaemos-rehearsal"
LABEL="label=com.docker.compose.project=${PROJECT}"

if [ "${BASH_VERSINFO[0]}" -lt 4 ]; then
    echo "bash 4 or later is needed (render-cors.sh uses mapfile) and this is bash ${BASH_VERSION}." >&2
    echo "On a Mac: brew install bash, then run: \"\$(brew --prefix)/bin/bash\" infra/scripts/rehearse-deploy.sh" >&2
    exit 2
fi
command -v git > /dev/null || { echo "git is needed" >&2; exit 2; }
# the pointer to a kept stack's folder lives in this checkout's git folder, which only its owner
# can write. A fixed name in a shared temporary folder could be planted by another account
STATE_DIR_FILE="$(git -C "${SOURCE_REPO}" rev-parse --absolute-git-dir)/${PROJECT}.dir"

export COMPOSE_PROJECT_NAME="${PROJECT}"
export PHAEMOS_BACKEND_IMAGE="${BACKEND_IMAGE}"

# succeeds only for a folder this script made: an absolute path named phaemos-rehearsal.*,
# a real folder (not a link), owned by this account and holding the marker file
is_rehearsal_dir() {
    local dir="$1"
    case "${dir}" in
        /*/"${PROJECT}".*) ;;
        *) return 1 ;;
    esac
    [ -d "${dir}" ] && [ ! -L "${dir}" ] && [ -O "${dir}" ] && [ -f "${dir}/${MARKER}" ]
}

# asks Docker for anything of the project that is left and says what. Fails when something is
# left or when Docker cannot answer, so a teardown can never claim a clean machine it has not seen
report_leftovers() {
    local containers volumes networks images
    if ! containers="$(docker ps -aq --filter "${LABEL}")" ||
        ! volumes="$(docker volume ls -q --filter "${LABEL}")" ||
        ! networks="$(docker network ls -q --filter "${LABEL}")" ||
        ! images="$(docker image ls -q "${BACKEND_IMAGE}")"; then
        echo "could not ask Docker what is left of ${PROJECT}. Check with: docker ps -a --filter ${LABEL}" >&2
        return 1
    fi
    if [ -n "${containers}${volumes}${networks}${images}" ]; then
        echo "LEFT BEHIND: $(wc -w <<< "${containers}" | tr -d ' ') container(s), $(wc -w <<< "${volumes}" | tr -d ' ') volume(s), $(wc -w <<< "${networks}" | tr -d ' ') network(s) and $(wc -w <<< "${images}" | tr -d ' ') image(s) of ${PROJECT}. Run: bash infra/scripts/rehearse-deploy.sh --down" >&2
        return 1
    fi
    echo "no container, volume, network or image of ${PROJECT} is left"
}

# removes every container, network and volume of the rehearsal project, the Nginx container,
# the image it built and the temporary copy. Only names that carry the project name are touched
compose_down() {
    local dir="$1"
    if [ -f "${dir}/repo/infra/docker-compose.prod.yml" ]; then
        docker compose -p "${PROJECT}" --env-file "${dir}/repo/backend/.env" -f "${dir}/repo/infra/docker-compose.prod.yml" \
            down --volumes --remove-orphans --timeout 10 > /dev/null 2>&1 || true
    fi
}
remove_dir() {
    local dir="$1"
    [ -n "${dir}" ] || return 0
    if is_rehearsal_dir "${dir}"; then
        rm -rf "${dir}"
    elif [ -e "${dir}" ]; then
        echo "left ${dir} alone: it is not a folder this script made" >&2
    fi
}
teardown() {
    local dir="${1:-}"
    echo "== tear down"
    docker rm -f "${NGINX_CONTAINER}" > /dev/null 2>&1 || true
    if [ -n "${dir}" ] && is_rehearsal_dir "${dir}"; then
        compose_down "${dir}"
    fi
    # anything left with the project's label, in case the copy was already gone
    docker ps -aq --filter "${LABEL}" | xargs -r docker rm -f > /dev/null 2>&1 || true
    docker volume ls -q --filter "${LABEL}" | xargs -r docker volume rm > /dev/null 2>&1 || true
    docker network ls -q --filter "${LABEL}" | xargs -r docker network rm > /dev/null 2>&1 || true
    docker image rm "${BACKEND_IMAGE}" > /dev/null 2>&1 || true
    remove_dir "${dir}"
    rm -f "${STATE_DIR_FILE}"
    report_leftovers
}

if [ "${1:-}" = "--down" ]; then
    teardown "$(cat "${STATE_DIR_FILE}" 2> /dev/null || true)"
    exit
fi
mode="full"
case "${1:-}" in
    "") ;;
    --static) mode="static" ;;
    *) echo "usage: bash infra/scripts/rehearse-deploy.sh [--static | --down]" >&2; exit 2 ;;
esac

for tool in docker openssl curl; do
    command -v "${tool}" > /dev/null || { echo "${tool} is needed" >&2; exit 2; }
done
if [ "${mode}" = "full" ]; then
    # a new run never tears down a kept stack or one that another run is using
    if [ -e "${STATE_DIR_FILE}" ]; then
        echo "a kept rehearsal is recorded in ${STATE_DIR_FILE}. Remove it first: bash infra/scripts/rehearse-deploy.sh --down" >&2
        exit 2
    fi
    if ! existing="$(docker ps -aq --filter "${LABEL}")$(docker volume ls -q --filter "${LABEL}")$(docker network ls -q --filter "${LABEL}")"; then
        echo "could not ask Docker whether a ${PROJECT} stack exists" >&2
        exit 2
    fi
    if [ -n "${existing}" ]; then
        echo "something of the ${PROJECT} project already exists (a kept stack or another run). Remove it first: bash infra/scripts/rehearse-deploy.sh --down" >&2
        exit 2
    fi
fi
# the system curl on macOS cannot always take a private CA, so prefer Homebrew's when it is there
CURL="curl"
[ -x /opt/homebrew/opt/curl/bin/curl ] && CURL=/opt/homebrew/opt/curl/bin/curl

# a template, so TMPDIR is honoured on macOS too
work="$(mktemp -d "${TMPDIR:-/tmp}/${PROJECT}.XXXXXX")"
chmod 700 "${work}"
: > "${work}/${MARKER}"
# the scripts this one runs (deploy.sh, migrate.sh, render-cors.sh) start with plain `bash`, so a
# folder holding only a link to the bash running this script goes first on PATH for them. The
# bash's own folder is not put first: on a CI runner it is /usr/bin, which also holds docker
mkdir "${work}/bash-first"
ln -s "${BASH}" "${work}/bash-first/bash"
PATH="${work}/bash-first:${PATH}"
export PATH
# only a full run has a stack to keep, so only it records its folder
[ "${mode}" = "full" ] && printf '%s\n' "${work}" > "${STATE_DIR_FILE}"
on_exit() {
    local rc=$?
    if [ "${REHEARSAL_KEEP:-}" = "yes" ] && [ "${mode}" = "full" ]; then
        echo "REHEARSAL_KEEP=yes: the stack is still up. Remove it with: bash infra/scripts/rehearse-deploy.sh --down"
    elif [ "${mode}" = "static" ]; then
        # --static started nothing that outlives it (docker run --rm), so only its folder goes
        remove_dir "${work}"
    else
        teardown "${work}" || { [ "${rc}" -ne 0 ] || rc=1; }
    fi
    if [ "${rc}" -eq 0 ]; then echo "rehearsal: PASSED"; else echo "rehearsal: FAILED (exit ${rc})" >&2; fi
    exit "${rc}"
}
trap on_exit EXIT
trap 'exit 130' INT TERM

echo "== copy of this checkout in ${work}"
(cd "${SOURCE_REPO}" && git ls-files -z -- backend infra) | while IFS= read -r -d '' path; do
    # a file git knows that was deleted on disk is simply not copied
    [ -f "${SOURCE_REPO}/${path}" ] || continue
    mkdir -p "${work}/repo/$(dirname "${path}")"
    cp -p "${SOURCE_REPO}/${path}" "${work}/repo/${path}"
done
repo="${work}/repo"

echo "== throwaway secrets"
# letters and digits only, as deploy.sh requires. Nothing is printed
rand() { openssl rand -hex "$1"; }
env_file="${repo}/backend/.env"
(
    umask 077
    cp "${repo}/backend/.env.example" "${env_file}"
    # the last value of a name wins, for Compose and for lib.sh's env_value alike
    {
        echo ""
        echo "# rehearsal values, made by rehearse-deploy.sh and removed with the stack"
        echo "ENVIRONMENT=production"
        echo "SECRET_KEY=$(rand 32)"
        echo "POSTGRES_DB=phaemos"
        echo "POSTGRES_USER=phaemos"
        echo "POSTGRES_PASSWORD=$(rand 24)"
        echo "POSTGRES_APP_USER=phaemos_app"
        echo "POSTGRES_APP_PASSWORD=$(rand 24)"
        echo "REDIS_PASSWORD=$(rand 24)"
        echo "ALLOWED_ORIGINS=https://dashboard.phaemos.com,https://phaemos.com"
        echo "DASHBOARD_URL=https://dashboard.phaemos.com"
        # a value that is not a real secret: the contact form then checks for a token and refuses an
        # empty one before it would call Cloudflare, which is what the post-launch check expects
        echo "TURNSTILE_SECRET_KEY=rehearsal-not-a-real-secret"
        # names only, so the providers list has something to report. No sign-in is attempted
        echo "GOOGLE_CLIENT_ID=rehearsal-google-client"
        echo "GITHUB_CLIENT_ID=rehearsal-github-client"
        # outside development the API refuses a provider whose redirect address is not https on a real host
        echo "GOOGLE_REDIRECT_URI=https://api.phaemos.com/api/v1/auth/google/callback"
        echo "GITHUB_REDIRECT_URI=https://api.phaemos.com/api/v1/auth/github/callback"
    } >> "${env_file}"
)
chmod 600 "${env_file}"
# GNU stat first: the BSD form means something else to GNU stat and prints a block of text
echo "backend/.env written with mode $(stat -c '%a' "${env_file}" 2> /dev/null || stat -f '%Lp' "${env_file}")"

# the certificate, the origins file and the main nginx.conf the container runs with
nginx_dir="${work}/nginx"
prepare_nginx() {
mkdir -p "${nginx_dir}/live"
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=${HOST}" \
    -addext "subjectAltName=DNS:${HOST}" \
    -keyout "${nginx_dir}/live/privkey.pem" -out "${nginx_dir}/live/fullchain.pem" 2> /dev/null
chmod 644 "${nginx_dir}/live/privkey.pem"
bash "${repo}/infra/scripts/render-cors.sh" > "${nginx_dir}/phaemos-cors-origins.conf"
cat > "${nginx_dir}/nginx.conf" <<'CONF'
# the rehearsal's main file. The droplet uses Ubuntu's own, which install.sh changes only in
# worker_connections. The site file is included unchanged from where the droplet keeps it
# the official image has the stream module built in, so no load_module line is needed
worker_processes 1;
events { worker_connections 4096; }
# the site proxies to 127.0.0.1:8000, the API's published port on the droplet. Here that
# address is inside this container, so it is forwarded to the API on the stack's network
stream {
    server {
        listen 127.0.0.1:8000;
        proxy_pass backend:8000;
    }
}
http {
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    access_log /dev/stdout;
    error_log /dev/stderr warn;
    include /etc/nginx/sites-enabled/*.conf;
}
CONF
}

if [ "${mode}" = "static" ]; then
    # no stack: the compose file must resolve with every required value set and Nginx must load
    # the site. --quiet prints nothing, so not even the throwaway values reach a log
    echo "== docker compose config (dummy values)"
    docker compose -p "${PROJECT}" --env-file "${env_file}" -f "${repo}/infra/docker-compose.prod.yml" config --quiet
    echo "the production compose file resolves"
    echo "== nginx -t on the repository's site"
    prepare_nginx
    # backend must resolve for the stream forward. With no stack it is pointed at the container itself
    docker run --rm --add-host backend:127.0.0.1 -e NGINX_ENTRYPOINT_QUIET_LOGS=1 \
        -v "${nginx_dir}/nginx.conf:/etc/nginx/nginx.conf:ro" \
        -v "${repo}/infra/nginx/api.phaemos.com.conf:/etc/nginx/sites-enabled/api.phaemos.com.conf:ro" \
        -v "${nginx_dir}/phaemos-cors-origins.conf:/etc/nginx/phaemos-cors-origins.conf:ro" \
        -v "${nginx_dir}/live:/etc/letsencrypt/live/${HOST}:ro" \
        "${NGINX_IMAGE}" nginx -t
    exit 0
fi

echo "== deploy.sh as a first install (project ${PROJECT})"
# a first install: there is no signed tag in a copy and no Nginx on the host. The prune is off
# because it would reach images that are not the rehearsal's
DEPLOY_FIRST_INSTALL=yes DEPLOY_SKIP_NGINX_CHECK=yes DEPLOY_PRUNE_IMAGES=no \
    "${BASH}" "${repo}/infra/scripts/deploy.sh"

echo "== Nginx"
prepare_nginx
network="$(docker network ls -q --filter "label=com.docker.compose.project=${PROJECT}" --filter "label=com.docker.compose.network=edge")"
[ -n "${network}" ] || { echo "the rehearsal's edge network was not found" >&2; exit 1; }
docker run -d --name "${NGINX_CONTAINER}" --label "com.docker.compose.project=${PROJECT}" \
    --network "${network}" -e NGINX_ENTRYPOINT_QUIET_LOGS=1 \
    -p "127.0.0.1:${HTTPS_PORT}:443" -p "127.0.0.1:${HTTP_PORT}:80" \
    -v "${nginx_dir}/nginx.conf:/etc/nginx/nginx.conf:ro" \
    -v "${repo}/infra/nginx/api.phaemos.com.conf:/etc/nginx/sites-enabled/api.phaemos.com.conf:ro" \
    -v "${nginx_dir}/phaemos-cors-origins.conf:/etc/nginx/phaemos-cors-origins.conf:ro" \
    -v "${nginx_dir}/live:/etc/letsencrypt/live/${HOST}:ro" \
    "${NGINX_IMAGE}" > /dev/null
docker exec "${NGINX_CONTAINER}" nginx -t
cmp -s "${SOURCE_REPO}/infra/nginx/api.phaemos.com.conf" "${repo}/infra/nginx/api.phaemos.com.conf" \
    || { echo "the mounted site file is not the repository's" >&2; exit 1; }
echo "nginx -t passed with infra/nginx/api.phaemos.com.conf unchanged"

ca="${nginx_dir}/live/fullchain.pem"
base="https://${HOST}:${HTTPS_PORT}"
resolve=(--resolve "${HOST}:${HTTPS_PORT}:127.0.0.1" --resolve "${HOST}:${HTTP_PORT}:127.0.0.1")
tls=("${CURL}" -sS --max-time 15 --cacert "${ca}" "${resolve[@]}")

# Nginx needs a moment to accept connections after the container starts
for _ in $(seq 1 20); do
    "${tls[@]}" -o /dev/null "${base}/livez" 2> /dev/null && break
    sleep 1
done

failures=0
check() {
    local name="$1" ok="$2" detail="$3"
    if [ "${ok}" = "yes" ]; then
        printf 'PASS  %-44s %s\n' "${name}" "${detail}"
    else
        printf 'FAIL  %-44s %s\n' "${name}" "${detail}"
        failures=$((failures + 1))
    fi
}
yes_if() { if "$@"; then echo yes; else echo no; fi; }

echo "== checks over TLS through Nginx"
body="$("${tls[@]}" "${base}/status" || true)"
check "/status says operational" "$(yes_if grep -q '"status":"operational"' <<< "${body}")" "${body:0:120}"

code="$("${tls[@]}" -o /dev/null -w '%{http_code}' "${base}/metrics" || true)"
check "/metrics is refused" "$(yes_if [ "${code}" = "404" ])" "HTTP ${code}"

# a handshake for another name is refused before any certificate is sent
"${CURL}" -sS --max-time 10 -k --resolve "unknown.example:${HTTPS_PORT}:127.0.0.1" -o /dev/null \
    "https://unknown.example:${HTTPS_PORT}/status" 2> /dev/null && rc=0 || rc=$?
check "TLS handshake for an unknown name is dropped" "$(yes_if [ "${rc}" -eq 35 ])" "curl exit ${rc} (35: handshake refused)"
# the right name in the handshake and a wrong Host header: Nginx closes without an answer (444).
# No HTTP status may come back. curl reports the closed connection as 52 (empty reply) or, over
# TLS when the close skips the TLS goodbye, as 56 (receive failure). Both mean no answer
# the probe runs in this shell, so the line can show what really came back
probe() {
    probe_code="$("$@" -o /dev/null -w '%{http_code}' 2> /dev/null)" && probe_rc=0 || probe_rc=$?
    probe_code="${probe_code:-000}"
}
no_answer() { [ "${probe_code}" = "000" ] && { [ "${probe_rc}" -eq 52 ] || [ "${probe_rc}" -eq 56 ]; }; }
probe "${tls[@]}" -H 'Host: unknown.example' "${base}/status"
check "unknown Host header gets no answer" "$(yes_if no_answer)" "HTTP ${probe_code}, curl exit ${probe_rc} (wanted 000 and exit 52 or 56)"
probe "${CURL}" -sS --max-time 10 -H 'Host: unknown.example' "http://127.0.0.1:${HTTP_PORT}/status"
check "unknown Host on plain HTTP gets no answer" "$(yes_if no_answer)" "HTTP ${probe_code}, curl exit ${probe_rc} (wanted 000 and exit 52 or 56)"

headers="$("${tls[@]}" -o /dev/null -D - "${base}/status" | tr -d '\r' || true)"
has_header() { grep -qi "^$1" <<< "${headers}"; }
check "Strict-Transport-Security" "$(yes_if has_header 'strict-transport-security: max-age=31536000')" "$(grep -i '^strict-transport' <<< "${headers}" || echo missing)"
check "X-Content-Type-Options: nosniff" "$(yes_if has_header 'x-content-type-options: nosniff')" "$(grep -i '^x-content-type' <<< "${headers}" || echo missing)"
check "Cache-Control: no-store" "$(yes_if has_header 'cache-control: no-store')" "$(grep -i '^cache-control' <<< "${headers}" || echo missing)"
check "Server header carries no version" "$(yes_if grep -qix 'server: nginx' <<< "${headers}")" "$(grep -i '^server:' <<< "${headers}" || echo missing)"
check "one Cache-Control header only" "$(yes_if [ "$(grep -ci '^cache-control' <<< "${headers}")" = "1" ])" "$(grep -ci '^cache-control' <<< "${headers}") found"

# the body limits: 64 kB everywhere, 600000 bytes on the batch route and 3 MB on the firmware upload
post_size() {
    local path="$1" bytes="$2"
    head -c "${bytes}" /dev/zero | tr '\0' 'a' > "${work}/body"
    "${tls[@]}" -o "${work}/answer" -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
        --data-binary "@${work}/body" "${base}${path}" || true
}
code="$(post_size /api/v1/contact 70000)"
check "70 kB to /api/v1/contact answers 413" "$(yes_if [ "${code}" = "413" ])" "HTTP ${code} $(head -c 80 "${work}/answer")"
check "the 413 uses the API's error shape" "$(yes_if grep -q '"code":"payload_too_large"' "${work}/answer")" "$(head -c 60 "${work}/answer")"
code="$(post_size /api/v1/telemetry 70000)"
check "70 kB to the single reading route is 413" "$(yes_if [ "${code}" = "413" ])" "HTTP ${code}"
code="$(post_size /api/v1/telemetry/batch 100000)"
check "100 kB to the batch route reaches the API" "$(yes_if [ "${code}" != "413" ] && [ "${code}" != "000" ])" "HTTP ${code} (the API refuses it, Nginx does not)"
code="$(post_size /api/v1/telemetry/batch 700000)"
check "700 kB to the batch route answers 413" "$(yes_if [ "${code}" = "413" ])" "HTTP ${code}"
code="$(post_size /api/v1/firmware/upload 3300000)"
check "3.3 MB to the firmware upload answers 413" "$(yes_if [ "${code}" = "413" ])" "HTTP ${code}"

redirect="$("${CURL}" -sS --max-time 10 "${resolve[@]}" -o /dev/null -w '%{http_code} %{redirect_url}' "http://${HOST}:${HTTP_PORT}/status" || true)"
check "plain HTTP redirects to HTTPS" "$(yes_if [ "${redirect}" = "301 https://${HOST}/status" ])" "${redirect}"

# overlapping requests to routes with their own rate limit. The limiter keeps its counters in
# Redis through Lua scripts, so a Redis user without the right to run them makes the request
# that loses a race answer 500. One request at a time never shows it. These go straight to the
# API's published port: Nginx's own limits would answer some of them first
burst() {
    local path="$1"
    for _ in $(seq 1 40); do printf '%s\n' "http://127.0.0.1:8000${path}"; done |
        xargs -P 20 -n 1 "${CURL}" -s -o /dev/null --max-time 30 -w '%{http_code}\n' 2> /dev/null || true
}
for path in /livez /status; do
    codes="$(burst "${path}")"
    ok_count="$(grep -c '^200$' <<< "${codes}" || true)"
    summary="$(sort <<< "${codes}" | uniq -c | awk '{ printf "%s x HTTP %s, ", $1, $2 }')"
    check "40 overlapping requests to ${path} answer 200" "$(yes_if [ "${ok_count}" = "40" ])" "${summary%, }"
done

echo "== post-launch-check.sh against the rehearsal's API"
# the dashboard, documentation and status page are not part of this stack, so only the API's
# checks run here. test-post-launch-check.sh covers the rest against stub servers
if "${BASH}" "${HERE}/post-launch-check.sh" --api "${base}" --providers google,github \
    --redirect "http://${HOST}:${HTTP_PORT}/status" --cacert "${ca}" "${resolve[@]}" --min-days 1; then
    check "post-launch-check.sh (API part)" yes "exit 0"
else
    check "post-launch-check.sh (API part)" no "non-zero exit"
fi

if [ "${failures}" -gt 0 ]; then
    echo "${failures} rehearsal check(s) failed" >&2
    echo "== API log (last 40 lines)" >&2
    docker compose -p "${PROJECT}" --env-file "${env_file}" -f "${repo}/infra/docker-compose.prod.yml" logs --tail 40 backend >&2 || true
    exit 1
fi
echo "every rehearsal check passed"
