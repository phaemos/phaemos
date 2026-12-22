#!/usr/bin/env bash
# tests that `make dev` applies the SQL migrations once the API has created its tables and before
# the dashboard starts. It also checks that the target stops plainly when it cannot. Run it
# anywhere: it starts no container and changes no file in the repository.
#
#   bash infra/scripts/test-make-dev.sh
#
# the recipe is the one `make -n dev` prints, run with stand-ins for docker, npm, sleep and date put
# first on the PATH. The docker stand-in answers the calls the recipe and migrate.sh make (the API
# check, the database container's id and psql) and logs each one, so the order can be read back.
# Its API check accepts only the real question (the API's own port, from inside the backend
# container) and answers it only from the STUB_API_READY_AT-th try, as an API still making its
# tables would. sleep and date share a stand-in clock, so the two-minute deadline runs in no time.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "${HERE}/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT
fail() {
    echo "FAIL: $*" >&2
    exit 1
}

stubs="${work}/bin"
mkdir "${stubs}"
cat > "${stubs}/docker" << 'EOF'
#!/usr/bin/env bash
# a stand-in for docker: logs each call and answers as a fresh development stack would
log() { printf '%s\n' "$*" >> "${STUB_LOG}"; }
case "$1 $2" in
    "compose up") log "up $*"; exit 0 ;;
    "compose ps") log "ps"; echo "stub-db-container"; exit 0 ;;
    "compose exec")
        # each try costs a second on the stand-in clock, as a real exec takes a while
        echo $(($(cat "${STUB_CLOCK}") + 1)) > "${STUB_CLOCK}"
        if [ "$#" -ne 7 ] || [ "$3 $4 $5 $6" != "-T backend python -c" ] \
            || [[ "$7" != *"urllib.request.urlopen('http://127.0.0.1:8000/'"* ]]; then
            log "unexpected docker $*"
            exit 9
        fi
        tries=$(($(cat "${STUB_TRIES}") + 1))
        echo "${tries}" > "${STUB_TRIES}"
        if [ -z "${STUB_API_DOWN:-}" ] && [ "${tries}" -ge "${STUB_API_READY_AT:-1}" ]; then
            log "api-check up"
            exit 0
        fi
        log "api-check down"
        exit 1
        ;;
esac
if [ "$1" = "exec" ]; then
    container=""
    for arg in "$@"; do
        case "${arg}" in -* | exec | PGOPTIONS=*) ;; *) container="${arg}"; break ;; esac
    done
    case "$*" in
        *"SELECT count"*) echo 0; exit 0 ;;
        *to_regclass*) echo t; exit 0 ;;
        *"SELECT sha256"*) exit 0 ;;
        *"CREATE TABLE IF NOT EXISTS public.schema_migrations"*) log "record-table ${container}"; exit 0 ;;
    esac
    body="$(cat)"
    case "${body}" in
        *"INSERT INTO public.schema_migrations"*)
            log "apply ${container}"
            [ -z "${STUB_MIGRATE_FAIL:-}" ] || { echo "ERROR: stand-in failure" >&2; exit 3; }
            ;;
    esac
    exit 0
fi
log "unexpected docker $*"
exit 9
EOF
cat > "${stubs}/npm" << 'EOF'
#!/usr/bin/env bash
printf 'npm %s\n' "$*" >> "${STUB_LOG}"
EOF
cat > "${stubs}/sleep" << 'EOF'
#!/usr/bin/env bash
echo $(($(cat "${STUB_CLOCK}") + ${1%.*})) > "${STUB_CLOCK}"
EOF
cat > "${stubs}/date" << 'EOF'
#!/usr/bin/env bash
if [ "$*" = "+%s" ]; then cat "${STUB_CLOCK}"; else exec /bin/date "$@"; fi
EOF
chmod +x "${stubs}/docker" "${stubs}/npm" "${stubs}/sleep" "${stubs}/date"
start=1000000

# -o: the signing key file counts as present, so the dry run prints only the dev recipe
recipe="$(make -s -n -C "${REPO}" -o infra/.env.dev dev)"
[ -n "${recipe}" ] || fail "make -n dev printed nothing"
# the recipe puts Docker Desktop's folder first on the PATH: the stand-ins take its place
recipe="${recipe//\/Applications\/Docker.app\/Contents\/Resources\/bin/${stubs}}"

run() {
    # run the recipe from the repository root as make would, with a fresh log
    export STUB_LOG="${work}/log" STUB_CLOCK="${work}/clock" STUB_TRIES="${work}/tries"
    : > "${STUB_LOG}"
    echo "${start}" > "${STUB_CLOCK}"
    echo 0 > "${STUB_TRIES}"
    (cd "${REPO}" && env -u MIGRATE_DEV_CONTAINER PATH="${stubs}:${PATH}" sh -c "${recipe}") > "${work}/out" 2>&1
}
line_of() {
    grep -n -m1 -- "$1" "${STUB_LOG}" | cut -d: -f1
}

echo "== the order in the recipe"
pos() {
    local before="${recipe%%"$1"*}"
    [ "${before}" != "${recipe}" ] || fail "the dev recipe has no '$1'"
    echo "${#before}"
}
up="$(pos 'docker compose up db redis backend')"
check="$(pos 'urllib.request.urlopen')"
migrate="$(pos 'infra/scripts/migrate.sh dev')"
dash="$(pos 'npm run dev')"
[ "${up}" -lt "${check}" ] || fail "the API check comes before the stack starts"
[ "${check}" -lt "${migrate}" ] || fail "the migrations come before the API check"
[ "${migrate}" -lt "${dash}" ] || fail "the dashboard starts before the migrations"
echo "ok    stack, API check, migrations, dashboard"

echo "== a first run"
# the API answers only on its third try: the tables are still being made before that
STUB_API_READY_AT=3 run || fail "make dev failed on a healthy stand-in stack: $(cat "${work}/out") $(cat "${STUB_LOG}")"
[ -z "$(line_of unexpected)" ] || fail "an unexpected docker call: $(grep unexpected "${STUB_LOG}")"
for step in up "api-check down" "api-check up" apply "npm run dev"; do
    [ -n "$(line_of "${step}")" ] || fail "no '${step}' in the run: $(cat "${STUB_LOG}")"
done
[ "$(line_of up)" -lt "$(line_of api-check)" ] || fail "the API was asked before the stack started"
[ "$(line_of 'api-check up')" -lt "$(line_of record-table)" ] || fail "migrate.sh ran before the API answered"
last_apply="$(grep -n 'apply' "${STUB_LOG}" | tail -n1 | cut -d: -f1)"
[ "${last_apply}" -lt "$(line_of 'npm run dev')" ] || fail "the dashboard started before the migrations ended"
applied="$(grep -c '^apply ' "${STUB_LOG}")"
files="$(find "${REPO}/backend/migrations" -maxdepth 1 -name '*.sql' | wc -l | tr -d ' ')"
[ "${applied}" = "${files}" ] || fail "${applied} of ${files} migration files applied"
if grep '^apply ' "${STUB_LOG}" | grep -qv '^apply stub-db-container$'; then
    fail "a migration went to a container other than the stack's own database: $(grep '^apply ' "${STUB_LOG}" | sort -u)"
fi
echo "ok    tables first, then ${applied} migration files to the stack's own database, then the dashboard"

echo "== the API never answers"
if STUB_API_DOWN=1 run; then fail "make dev carried on although the API never answered"; fi
[ -z "$(line_of 'npm run dev')" ] || fail "the dashboard started without the migrations"
[ -z "$(line_of apply)" ] || fail "a migration ran although the API never answered"
grep -q 'migrations were NOT applied' "${work}/out" || fail "nothing says the migrations were not applied: $(cat "${work}/out")"
grep -q 'make migrate' "${work}/out" || fail "nothing says what to run"
grep -q 'docker compose logs db backend' "${work}/out" || fail "the message does not name the db log: $(cat "${work}/out")"
waited=$(($(cat "${STUB_CLOCK}") - start))
[ "${waited}" -ge 120 ] || fail "gave up after ${waited} s on the stand-in clock, before two minutes"
[ "${waited}" -le 125 ] || fail "gave up after ${waited} s on the stand-in clock, well past two minutes"
echo "ok    stops after two minutes (${waited} s), before the dashboard, names the db log and make migrate"

echo "== a migration fails"
if STUB_MIGRATE_FAIL=1 run; then fail "make dev carried on after a failed migration"; fi
[ -n "$(line_of apply)" ] || fail "no migration was attempted"
[ -z "$(line_of 'npm run dev')" ] || fail "the dashboard started after a failed migration"
grep -q 'NOT all applied' "${work}/out" || fail "nothing says the migrations were not applied: $(cat "${work}/out")"
grep -q 'make migrate' "${work}/out" || fail "nothing says what to run"
echo "ok    stops before the dashboard and says to run make migrate"

echo "all make dev checks passed"
