#!/usr/bin/env bash
# read-only checks of a live deployment: TLS on each address, /status, the providers list, the
# contact form and ingest refusals, the dashboard's security headers, the docs search index, the
# status page and the redirect from HTTP to HTTPS on each address. It prints one pass or fail
# line per check and exits non-zero when any check fails.
#
#   bash infra/scripts/post-launch-check.sh --api https://api.phaemos.com \
#       --dashboard https://dashboard.phaemos.com --docs https://docs.phaemos.com \
#       --status-page https://status.phaemos.com --providers google,github
#
# it is READ ONLY and safe to run against production at any time. It sends GET requests, plus
# two kinds of POST that the API must refuse before it does anything: a contact message with no
# Turnstile token (refused before any email is sent) and a reading with no device key or a
# wrong one (refused before anything is stored). It never signs in, registers or stores data.
# The contact form allows 3 messages an hour from one address, so do not run it more than
# twice in an hour from the same address. Never point it at a development stack: an API with
# ENVIRONMENT=development and no Turnstile secret accepts the contact message and sends it.
#
#   --api URL             the API's base address
#   --dashboard URL       the dashboard's base address
#   --docs URL            the documentation site's base address
#   --status-page URL     the status page's address
#   --providers LIST      sign-in providers that must be listed, comma separated (google,github)
#   --dashboard-path P    the dashboard page whose headers are checked (default /login)
#   --redirect URL        a plain HTTP address that must redirect to HTTPS. Repeatable. The
#                         default is http://HOST/ for every base address given
#   --min-days N          a certificate must be valid for at least N more days (default 14)
#   --cacert FILE         trust this CA as well (for a rehearsal with a self-signed certificate)
#   --resolve H:P:ADDR    passed to curl and used for the certificate check. Repeatable
#
# a base address that is not given has its checks printed as SKIP. To check a whole deployment give all
# four. CURL names the curl to use (default curl). Exit 0 when every check that ran passed, 1
# when one failed and 2 when the script was called wrongly.
set -euo pipefail

api="" dashboard="" docs="" status_page="" providers="" dashboard_path="/login"
min_days=14 cacert=""
redirects=() resolves=()

usage() {
    # the header comment, up to the first line that is not a comment
    awk 'NR == 1 { next } !/^#/ { exit } { sub(/^# ?/, ""); print }' "${BASH_SOURCE[0]}"
}
bad_call() {
    echo "$*" >&2
    echo "run with --help for the options" >&2
    exit 2
}
while [ "$#" -gt 0 ]; do
    case "$1" in
        -h | --help) usage; exit 0 ;;
        --api | --dashboard | --docs | --status-page | --providers | --dashboard-path | --redirect | --min-days | --cacert | --resolve)
            [ "$#" -ge 2 ] && [ -n "$2" ] || bad_call "$1 needs a value"
            ;;
        *) bad_call "unknown argument: $1" ;;
    esac
    case "$1" in
        --api) api="$2" ;;
        --dashboard) dashboard="$2" ;;
        --docs) docs="$2" ;;
        --status-page) status_page="$2" ;;
        --providers) providers="$2" ;;
        --dashboard-path) dashboard_path="$2" ;;
        --redirect) redirects+=("$2") ;;
        --min-days) min_days="$2" ;;
        --cacert) cacert="$2" ;;
        --resolve) resolves+=("$2") ;;
    esac
    shift 2
done
[[ "${min_days}" =~ ^[0-9]+$ ]] || { echo "--min-days takes a whole number" >&2; exit 2; }
if [ -z "${api}${dashboard}${docs}${status_page}" ]; then
    echo "give at least one of --api, --dashboard, --docs and --status-page" >&2
    exit 2
fi
for tool in curl openssl; do
    command -v "${tool}" > /dev/null || { echo "${tool} is needed" >&2; exit 2; }
done

CURL="${CURL:-curl}"
api="${api%/}" dashboard="${dashboard%/}" docs="${docs%/}" status_page="${status_page%/}"
work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT

fetch=("${CURL}" -sS --max-time 20)
[ -n "${cacert}" ] && fetch+=(--cacert "${cacert}")
for r in ${resolves[@]+"${resolves[@]}"}; do fetch+=(--resolve "${r}"); done

failures=0
skipped=0
pass() { printf 'PASS  %-46s %s\n' "$1" "$2"; }
fail() { printf 'FAIL  %-46s %s\n' "$1" "$2"; failures=$((failures + 1)); }
skip() { printf 'SKIP  %-46s %s\n' "$1" "$2"; skipped=$((skipped + 1)); }

# GET or POST one address. Leaves the body in $work/body and the headers in $work/headers and
# prints the status code (000 when there was no answer at all). Both files start empty, so a
# request with no answer never shows the previous answer and reading them never fails
request() {
    : > "${work}/body"
    : > "${work}/headers"
    "${fetch[@]}" -o "${work}/body" -D "${work}/headers" -w '%{http_code}' "$@" 2> "${work}/error" || true
}
header() {
    # a missing header is an empty answer, not an error that would stop the script
    { tr -d '\r' < "${work}/headers" | grep -i "^$1:" || true; } | tail -n 1 | cut -d: -f2- | sed 's/^ //'
}
# the answers come from the network, so anything but printable text is shown as a space and
# can never move the cursor or repaint the terminal
printable() {
    tr -c '[:print:]' ' '
}
first_line() {
    head -c 120 "${work}/body" | printable
}

host_of() { sed -E 's#^[a-z]+://([^/:]+).*#\1#' <<< "$1"; }
port_of() {
    local p
    p="$(sed -nE 's#^[a-z]+://[^/:]+:([0-9]+).*#\1#p' <<< "$1")"
    if [ -n "${p}" ]; then echo "${p}"; elif [[ "$1" == https://* ]]; then echo 443; else echo 80; fi
}
# the address a --resolve entry gives for host:port. Without one it is the host itself
connect_addr() {
    local r
    for r in ${resolves[@]+"${resolves[@]}"}; do
        if [ "${r%:*}" = "$1:$2" ]; then echo "${r##*:}"; return; fi
    done
    echo "$1"
}

# 1. the certificate: curl checks the chain and the name, openssl checks how long it has left
check_tls() {
    local base="$1" label host port addr cert end
    label="TLS $(host_of "${base}")"
    if [[ "${base}" != https://* ]]; then
        fail "${label}" "${base} is not an https address"
        return
    fi
    host="$(host_of "${base}")"
    port="$(port_of "${base}")"
    if ! "${fetch[@]}" -o /dev/null "${base}/" 2> "${work}/error"; then
        fail "${label}" "not valid: $(head -n 1 "${work}/error")"
        return
    fi
    addr="$(connect_addr "${host}" "${port}")"
    cert="$(openssl s_client -connect "${addr}:${port}" -servername "${host}" < /dev/null 2> /dev/null | openssl x509 2> /dev/null || true)"
    if [ -z "${cert}" ]; then
        fail "${label}" "could not read the certificate"
        return
    fi
    end="$(openssl x509 -noout -enddate <<< "${cert}" | cut -d= -f2)"
    if openssl x509 -noout -checkend "$((min_days * 86400))" <<< "${cert}" > /dev/null; then
        pass "${label}" "valid, expires ${end}"
    else
        fail "${label}" "expires ${end}, less than ${min_days} days away"
    fi
}

check_api() {
    local code body p missing=""
    code="$(request "${api}/status")"
    if [ "${code}" = "200" ] && grep -Eq '"model": *"error"' "${work}/body"; then
        # deploy.sh stops on this too: readings would be stored without a score
        fail "API /status is operational" "the anomaly model cannot be loaded: $(first_line)"
    elif [ "${code}" = "200" ] && grep -Eq '"status": *"operational"' "${work}/body"; then
        pass "API /status is operational" "$(first_line)"
    else
        fail "API /status is operational" "HTTP ${code} $(first_line)"
    fi

    if [ -n "${providers}" ]; then
        code="$(request "${api}/api/v1/auth/providers")"
        body="$(printable < "${work}/body")"
        IFS=',' read -r -a wanted <<< "${providers}"
        for p in "${wanted[@]}"; do
            grep -q "\"${p}\"" <<< "${body}" || missing+="${p} "
        done
        if [ "${code}" = "200" ] && [ -z "${missing}" ]; then
            pass "API lists the sign-in providers" "${body}"
        else
            fail "API lists the sign-in providers" "HTTP ${code} ${body:0:100}${missing:+ missing: ${missing% }}"
        fi
    else
        skip "API lists the sign-in providers" "no --providers given"
    fi

    # a complete message with no Turnstile token. The API must refuse it as a failed check (422
    # challenge_failed). 503 contact_unavailable means TURNSTILE_SECRET_KEY is not set
    code="$(request -X POST -H 'Content-Type: application/json' \
        --data '{"name":"Post-launch check","email":"post-launch-check@example.com","subject":"Post-launch check","message":"This message has no Turnstile token and must be refused."}' \
        "${api}/api/v1/contact")"
    if [ "${code}" = "422" ] && grep -Eq '"code": *"challenge_failed"' "${work}/body"; then
        pass "contact form refuses a missing Turnstile token" "HTTP 422 challenge_failed"
    else
        fail "contact form refuses a missing Turnstile token" "HTTP ${code} $(first_line)"
    fi

    # a reading with no device key, then with a wrong one. Neither may be accepted. An empty
    # reading is valid (every field is optional), so a 422 here must be about the missing header
    code="$(request -X POST -H 'Content-Type: application/json' --data '{}' "${api}/api/v1/telemetry")"
    if [ "${code}" = "401" ] || { [ "${code}" = "422" ] && grep -qi 'x-api-key' "${work}/body"; }; then
        pass "ingest refuses a request with no key" "HTTP ${code}"
    else
        fail "ingest refuses a request with no key" "HTTP ${code} $(first_line)"
    fi
    code="$(request -X POST -H 'Content-Type: application/json' -H 'X-API-Key: post-launch-check-not-a-key' \
        --data '{}' "${api}/api/v1/telemetry")"
    if [ "${code}" = "401" ] && grep -Eq '"code": *"device_key_invalid"' "${work}/body"; then
        pass "ingest refuses a wrong key" "HTTP 401 device_key_invalid"
    else
        fail "ingest refuses a wrong key" "HTTP ${code} $(first_line)"
    fi
}

check_dashboard() {
    local code csp missing="" want
    code="$(request "${dashboard}${dashboard_path}")"
    if [ "${code}" != "200" ]; then
        fail "dashboard security headers and policy" "HTTP ${code} for ${dashboard}${dashboard_path}"
        return
    fi
    csp="$(header content-security-policy)"
    [ -n "${csp}" ] || missing+="Content-Security-Policy; "
    for want in "default-src 'self'" "frame-ancestors 'none'" "'nonce-"; do
        [[ "${csp}" == *"${want}"* ]] || missing+="CSP ${want}; "
    done
    [[ "$(header strict-transport-security)" == *max-age=* ]] || missing+="Strict-Transport-Security; "
    [ "$(header x-frame-options)" = "DENY" ] || missing+="X-Frame-Options DENY; "
    [ "$(header x-content-type-options)" = "nosniff" ] || missing+="X-Content-Type-Options nosniff; "
    [ -n "$(header referrer-policy)" ] || missing+="Referrer-Policy; "
    if [ -z "${missing}" ]; then
        pass "dashboard security headers and policy" "CSP with a nonce, HSTS, frame, type and referrer headers"
    else
        fail "dashboard security headers and policy" "missing: ${missing%; }"
    fi
}

check_docs() {
    local code
    # MkDocs Material builds its search from this file. Without it the search box finds nothing
    code="$(request "${docs}/search/search_index.json")"
    if [ "${code}" = "200" ] && grep -q '"docs"' "${work}/body"; then
        pass "docs site serves its search index" "$(wc -c < "${work}/body" | tr -d ' ') bytes"
    else
        fail "docs site serves its search index" "HTTP ${code} $(first_line)"
    fi
}

check_status_page() {
    local code
    code="$(request -L "${status_page}/")"
    if [ "${code}" = "200" ]; then
        pass "status page answers" "HTTP 200"
    else
        fail "status page answers" "HTTP ${code}"
    fi
}

# the redirect must go to https on the same host: a redirect to another site is a fault too
check_redirect() {
    local url="$1" code location host
    code="$("${fetch[@]}" -o /dev/null -w '%{http_code} %{redirect_url}' "${url}" 2> /dev/null | printable || true)"
    location="${code#* }"
    code="${code%% *}"
    host="$(host_of "${url}")"
    if [[ "${code}" =~ ^30[1278]$ ]] && { [ "${location}" = "https://${host}" ] || [[ "${location}" == "https://${host}/"* ]]; }; then
        pass "HTTP redirects to HTTPS: $(host_of "${url}")" "${code} to ${location}"
    else
        fail "HTTP redirects to HTTPS: $(host_of "${url}")" "${code:-000} ${location}"
    fi
}

echo "post-launch checks (read only)"
for base in "${api}" "${dashboard}" "${docs}" "${status_page}"; do
    [ -n "${base}" ] && check_tls "${base}"
done
if [ -n "${api}" ]; then check_api; else skip "API checks" "no --api given"; fi
if [ -n "${dashboard}" ]; then check_dashboard; else skip "dashboard security headers and policy" "no --dashboard given"; fi
if [ -n "${docs}" ]; then check_docs; else skip "docs site serves its search index" "no --docs given"; fi
if [ -n "${status_page}" ]; then check_status_page; else skip "status page answers" "no --status-page given"; fi
if [ "${#redirects[@]}" -eq 0 ]; then
    for base in "${api}" "${dashboard}" "${docs}" "${status_page}"; do
        [ -n "${base}" ] && redirects+=("http://$(host_of "${base}")/")
    done
fi
for url in "${redirects[@]}"; do
    check_redirect "${url}"
done

if [ "${failures}" -gt 0 ]; then
    echo "${failures} check(s) failed" >&2
    exit 1
fi
if [ "${skipped}" -gt 0 ]; then
    echo "every check that ran passed (${skipped} skipped)"
else
    echo "every check passed"
fi
