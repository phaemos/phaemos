#!/usr/bin/env bash
# tests what deploy.sh hands the stack beyond the guard tests in backend/tests/test_deploy_script.py:
# the release version taken from the tag, the image prune switch and its default. It checks the
# version restore.sh hands the API it starts again. It also checks what the production compose file makes
# of them (RELEASE_VERSION, the health checks and the Redis user's exact access rule). deploy.sh
# and restore.sh run in a throwaway git repository with stand-ins for docker and curl first on
# PATH, so nothing starts. The compose cases run the real `docker compose config` on dummy
# values, which needs the docker CLI and no daemon.
#
#   bash infra/scripts/test-deploy-release.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INFRA="$(cd "${HERE}/.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT
fail() {
    echo "FAIL: $*" >&2
    exit 1
}
command -v docker > /dev/null || fail "the docker CLI is needed for the compose cases"
command -v ssh-keygen > /dev/null || fail "ssh-keygen is needed to sign the test tag"

# the stand-ins. docker logs each call with the RELEASE_VERSION it was given and answers the
# questions deploy.sh, db-role.sh and migrate.sh ask. It reads what is piped to it, so deploy.sh
# runs with stdin closed or a call with nothing piped would wait for ever. curl answers /status
# as operational
stub="${work}/bin"
mkdir "${stub}"
cat > "${stub}/docker" <<'STUB'
#!/usr/bin/env bash
[ -t 0 ] || cat > /dev/null
all="$*"
case "${all}" in
    "image prune"*) echo "prune" >> "${FAKE_LOG}"; exit 0 ;;
esac
verb=""
seen_f=""
for a in "$@"; do
    if [ -n "${seen_f}" ]; then seen_f=""; continue; fi
    case "${a}" in
        -f | --env-file | -p) seen_f=1 ;;
        compose | -*) ;;
        *) verb="${a}"; break ;;
    esac
done
echo "${verb} RELEASE_VERSION=${RELEASE_VERSION-<unset>}" >> "${FAKE_LOG}"
case "${all}" in
    *"to_regclass('public.devices')"*) echo "${FAKE_SCHEMA_EXISTS:-f}" ;;
    *"count(*) FROM public.schema_migrations"*) echo 0 ;;
    *'printf %s "$POSTGRES_DB"'*) printf db ;;
esac
exit 0
STUB
cat > "${stub}/curl" <<'STUB'
#!/bin/sh
case "$*" in
    *http_code*) printf '200' ;;
    *) printf '%s' '{"status":"operational","database":"ok","redis":"ok","model":"none"}' ;;
esac
STUB
chmod +x "${stub}"/*

# a throwaway checkout holding the scripts, the compose file and the Nginx site
repo="${work}/repo"
mkdir -p "${repo}/infra/nginx" "${repo}/backend/migrations"
cp -R "${INFRA}/scripts" "${repo}/infra/scripts"
cp -R "${INFRA}/sql" "${repo}/infra/sql"
cp "${INFRA}/docker-compose.prod.yml" "${repo}/infra/"
cp "${INFRA}/nginx/api.phaemos.com.conf" "${repo}/infra/nginx/"
printf -- '-- a\nSELECT 1;\n' > "${repo}/backend/migrations/001_a.sql"
printf 'backend/.env\n' > "${repo}/.gitignore"
(
    umask 077
    {
        echo "SECRET_KEY=$(printf 'k%.0s' $(seq 1 64))"
        echo "POSTGRES_DB=db"
        echo "POSTGRES_USER=owner"
        echo "POSTGRES_PASSWORD=aaaaaaaaaaaaaaaaaaaaaaaa"
        echo "POSTGRES_APP_USER=app"
        echo "POSTGRES_APP_PASSWORD=bbbbbbbbbbbbbbbbbbbbbbbb"
        echo "REDIS_PASSWORD=cccccccccccccccccccccccc"
        echo "ALLOWED_ORIGINS=https://dashboard.example.org,https://example.org"
    } > "${repo}/backend/.env"
)
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.org GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.org
g() { git -C "${repo}" "$@"; }
g init -q -b main
g add -A
g -c core.hooksPath=/dev/null commit -q -m release
ssh-keygen -q -t ed25519 -N '' -C t -f "${work}/sign"
printf 'release@example.org namespaces="git" %s\n' "$(cat "${work}/sign.pub")" > "${work}/allowed_signers"

log="${work}/calls.log"
# runs deploy.sh with the given VAR=value settings and sets deploy_code
run_deploy() {
    : > "${log}"
    deploy_code=0
    env -u SECRET_KEY -u POSTGRES_PASSWORD -u REDIS_PASSWORD -u POSTGRES_USER -u RELEASE_VERSION \
        PATH="${stub}:${PATH}" HOME="${work}" FAKE_LOG="${log}" \
        DEPLOY_ALLOWED_SIGNERS="${work}/allowed_signers" STATUS_URL="http://127.0.0.1:1/status" \
        DEPLOY_SKIP_NGINX_CHECK=yes "$@" \
        bash "${repo}/infra/scripts/deploy.sh" < /dev/null > "${work}/deploy.out" 2>&1 || deploy_code=$?
    [ "${deploy_code}" = "0" ] || fail "deploy.sh exited ${deploy_code}: $(tail -n 5 "${work}/deploy.out")"
}
# every compose start must carry the version
expect_version() {
    local want="$1" case_name="$2" ups
    ups="$(grep -c '^up ' "${log}" || true)"
    [ "${ups}" -ge 2 ] || fail "${case_name}: deploy.sh made ${ups} compose up calls, wanted the database and the stack"
    if grep '^up ' "${log}" | grep -qv " RELEASE_VERSION=${want}\$"; then
        fail "${case_name}: compose was started with $(grep '^up ' "${log}" | grep -v " RELEASE_VERSION=${want}\$" | head -n 1), wanted RELEASE_VERSION=${want}"
    fi
    echo "ok    ${case_name}: every compose start gets RELEASE_VERSION=${want}"
}

echo "== the release version"
run_deploy DEPLOY_FIRST_INSTALL=yes
expect_version unreleased "a first install with no tag"

g tag release-candidate
g tag v1.2
g tag v1.2.3-rc1
run_deploy DEPLOY_FIRST_INSTALL=yes
expect_version unreleased "a first install with only tags that are not versions"

g tag v1.2.3
run_deploy DEPLOY_FIRST_INSTALL=yes
expect_version 1.2.3 "a first install at tag v1.2.3"

# a signed tag decides the version, not another version-shaped tag at the same commit
g tag v9.9.9
g -c gpg.format=ssh -c "user.signingkey=${work}/sign.pub" tag -s -m v2.8.0 v2.8.0
run_deploy FAKE_SCHEMA_EXISTS=t
grep -q 'release: v2.8.0 at commit' "${work}/deploy.out" || fail "the signed tag did not verify: $(tail -n 5 "${work}/deploy.out")"
expect_version 2.8.0 "a signed release v2.8.0 beside an unsigned v9.9.9"

echo "== the image prune"
run_deploy FAKE_SCHEMA_EXISTS=t
[ "$(grep -c '^prune$' "${log}")" = "1" ] || fail "the default deploy did not prune old images once"
echo "ok    a deploy prunes old images by default"
run_deploy FAKE_SCHEMA_EXISTS=t DEPLOY_PRUNE_IMAGES=yes
[ "$(grep -c '^prune$' "${log}")" = "1" ] || fail "DEPLOY_PRUNE_IMAGES=yes did not prune"
echo "ok    DEPLOY_PRUNE_IMAGES=yes prunes"
run_deploy FAKE_SCHEMA_EXISTS=t DEPLOY_PRUNE_IMAGES=no
grep -q '^prune$' "${log}" && fail "DEPLOY_PRUNE_IMAGES=no still pruned"
echo "ok    DEPLOY_PRUNE_IMAGES=no skips the prune"

echo "== the version restore.sh starts the API with"
dump="${work}/phaemos-test.sql.gz"
printf 'SELECT 1;\n-- PostgreSQL database dump complete\n' | gzip -c > "${dump}"
# runs restore.sh with the given VAR=value settings, answering its question with the database name
run_restore() {
    : > "${log}"
    local code=0
    printf 'db\n' | env -u SECRET_KEY -u POSTGRES_PASSWORD -u REDIS_PASSWORD -u POSTGRES_USER -u RELEASE_VERSION \
        PATH="${stub}:${PATH}" HOME="${work}" FAKE_LOG="${log}" "$@" \
        bash "${repo}/infra/scripts/restore.sh" "${dump}" > "${work}/restore.out" 2>&1 || code=$?
    [ "${code}" = "0" ] || fail "restore.sh exited ${code}: $(tail -n 5 "${work}/restore.out")"
    grep -q '^restored\.' "${work}/restore.out" || fail "restore.sh did not finish: $(tail -n 5 "${work}/restore.out")"
    grep -q '^stop ' "${log}" || fail "restore.sh never stopped the API, so the case proves nothing"
}
# a new commit with one version tag, as a droplet sits after deploy.sh checked out a release
g -c core.hooksPath=/dev/null commit -q --allow-empty -m next
run_restore
expect_version unreleased "a restore at a commit with no version tag"
g tag v3.1.0
run_restore
expect_version 3.1.0 "a restore at tag v3.1.0"
run_restore RELEASE_VERSION=3.1.1
expect_version 3.1.1 "a restore with RELEASE_VERSION set in the shell"

echo "== the compose file"
# the real compose CLI on dummy values. The output holds them, so it stays in the temp folder
compose_json() {
    env -u RELEASE_VERSION "$@" docker compose --env-file "${repo}/backend/.env" \
        -f "${repo}/infra/docker-compose.prod.yml" config --format json > "${work}/config.json" 2> "${work}/config.err" ||
        fail "docker compose config failed: $(cat "${work}/config.err")"
}
read_config() {
    python3 -c 'import json, sys
c = json.load(open(sys.argv[1]))
s = c["services"]
print("version=" + str(s["backend"]["environment"].get("RELEASE_VERSION")))
print("api_check=" + " ".join(s["backend"]["healthcheck"]["test"]))
print("db_check=" + " ".join(s["db"]["healthcheck"]["test"]))
print("redis_command=" + " ".join(s["redis"]["command"] or []) + " " + " ".join(s["redis"].get("entrypoint") or []))
# the ACL file is written by one printf: its format string, split at each literal \\n, is the
# whole set of user rules Redis loads
script = " ".join(s["redis"]["command"] or [])
fmt = [line for line in script.splitlines() if "user phaemos" in line]
if len(fmt) == 1 and fmt[0].count("\x27") >= 2:
    for rule in fmt[0].split("\x27")[1].split("\\n"):
        if rule:
            print("redis_acl=" + rule)
' "${work}/config.json"
}
compose_json RELEASE_VERSION=2.8.0
config="$(read_config)"
grep -qx 'version=2.8.0' <<< "${config}" || fail "the API does not get the exported RELEASE_VERSION: $(grep '^version=' <<< "${config}")"
echo "ok    the API gets the RELEASE_VERSION deploy.sh exports"
compose_json
config="$(read_config)"
grep -qx 'version=unreleased' <<< "${config}" || fail "with no RELEASE_VERSION the API should report unreleased: $(grep '^version=' <<< "${config}")"
echo "ok    with no RELEASE_VERSION the API reports unreleased"
grep -q '^api_check=.*http://127\.0\.0\.1:8000/livez' <<< "${config}" || fail "the API's health check does not call /livez: $(grep '^api_check=' <<< "${config}")"
echo "ok    the API's health check calls /livez"
grep -q '^db_check=CMD-SHELL exec pg_isready ' <<< "${config}" || fail "the database check must exec pg_isready so no orphan reaches the postmaster: $(grep '^db_check=' <<< "${config}")"
echo "ok    the database check runs pg_isready in place of its shell"
# the whole rule, so dropping -@admin or -@dangerous fails as surely as losing EVALSHA
want_acl="redis_acl=user default off
redis_acl=user phaemos on >%s ~* &* +@all -@admin -@dangerous -@scripting +evalsha +script|load"
got_acl="$(grep '^redis_acl=' <<< "${config}" || true)"
[ "${got_acl}" = "${want_acl}" ] || fail "the Redis users differ from the reviewed rules. Wanted:
${want_acl}
Got:
${got_acl}"
echo "ok    the Redis default user is off and the API's user has exactly +@all -@admin -@dangerous -@scripting +evalsha +script|load"
echo "deploy release checks passed"
