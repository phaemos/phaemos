#!/usr/bin/env bash
# tests post-launch-check.sh against a stub server on this computer, so no real service is
# asked. The stub answers like the four live services (the API, the dashboard, the docs site and
# the status page) over HTTPS with a certificate made here, plus plain HTTP that redirects. Each
# failure case switches one behaviour of the stub and checks that exactly that check fails.
#
#   bash infra/scripts/test-post-launch-check.sh
#
# needs python3, openssl and curl. CURL names the curl to use, as for the script itself.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
work="$(mktemp -d)"
stub_pid=""
cleanup() {
    [ -n "${stub_pid}" ] && kill "${stub_pid}" 2> /dev/null || true
    rm -rf "${work}"
}
trap cleanup EXIT
fail() {
    echo "FAIL: $*" >&2
    exit 1
}
if [ -z "${CURL:-}" ] && [ -x /opt/homebrew/opt/curl/bin/curl ]; then
    # the system curl on macOS cannot always take a private CA
    export CURL=/opt/homebrew/opt/curl/bin/curl
fi

# a private CA and two server certificates for the four names: one valid for 90 days and one
# for 5, which the default of 14 days must refuse
names="api.test dashboard.test docs.test status.test"
san="$(for n in ${names}; do printf 'DNS:%s,' "${n}"; done)"
openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj "/CN=post-launch test CA" \
    -keyout "${work}/ca.key" -out "${work}/ca.pem" 2> /dev/null
make_cert() {
    openssl req -newkey rsa:2048 -nodes -subj "/CN=api.test" -keyout "${work}/$1.key" -out "${work}/$1.csr" 2> /dev/null
    printf 'subjectAltName=%s\n' "${san%,}" > "${work}/$1.ext"
    openssl x509 -req -in "${work}/$1.csr" -CA "${work}/ca.pem" -CAkey "${work}/ca.key" -CAcreateserial \
        -days "$2" -extfile "${work}/$1.ext" -out "${work}/$1.pem" 2> /dev/null
}
make_cert long 90
make_cert short 5

cat > "${work}/stub.py" <<'PY'
import json, ssl, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

work, cert = sys.argv[1], sys.argv[2]

def modes():
    with open(f"{work}/mode") as f:
        return set(f.read().split())

class Handler(BaseHTTPRequestHandler):
    scheme = "https"

    def log_message(self, *args):
        pass

    def note(self):
        # every request is recorded, so the test can prove the script only reads
        with open(f"{work}/requests.log", "a") as f:
            f.write(f"{self.command} {self.scheme}://{self.host()}{self.path}\n")

    def do_PUT(self):
        self.note(); self.send(405, {"code": "method_not_allowed"})

    do_DELETE = do_PATCH = do_PUT

    def send(self, code, body, headers=()):
        data = body if isinstance(body, bytes) else json.dumps(body, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def host(self):
        return (self.headers.get("Host") or "").split(":")[0]

    def do_GET(self):
        self.note()
        m, host, path = modes(), self.host(), self.path
        if host == "api.test":
            if path == "/status":
                return self.send(200, {"status": "degraded" if "degraded" in m else "operational", "api": "ok",
                                       "model": "error" if "model-error" in m else "ok"})
            if path == "/api/v1/auth/providers":
                if "providers-escape" in m:
                    return self.send(200, b'{"providers":["google","github"],"note":"\x1b[2Jcleared"}')
                return self.send(200, {"providers": ["google"] if "one-provider" in m else ["google", "github"]})
            return self.send(200, {"status": "ok"})
        if host == "dashboard.test" and path == "/login":
            csp = "default-src 'self'; script-src 'self' 'nonce-abc123'; frame-ancestors 'none'"
            if "csp-no-nonce" in m:
                csp = "default-src 'self'; script-src 'self'; frame-ancestors 'none'"
            if "csp-framable" in m:
                csp = "default-src 'self'; script-src 'self' 'nonce-abc123'"
            if "csp-default-any" in m:
                csp = "default-src *; script-src 'self' 'nonce-abc123'; frame-ancestors 'none'"
            headers = []
            if "no-hsts" not in m:
                headers.append(("Strict-Transport-Security", "max-age=63072000"))
            if "no-xfo" not in m:
                headers.append(("X-Frame-Options", "SAMEORIGIN" if "xfo-sameorigin" in m else "DENY"))
            if "no-nosniff" not in m:
                headers.append(("X-Content-Type-Options", "nosniff"))
            if "no-referrer" not in m:
                headers.append(("Referrer-Policy", "strict-origin-when-cross-origin"))
            if "no-csp" not in m:
                headers.append(("Content-Security-Policy", csp))
            return self.send(200, b"<html></html>", headers)
        if host == "docs.test" and path == "/search/search_index.json" and "no-search" not in m:
            if "search-html" in m:
                return self.send(200, b"<html>Page not found</html>")
            return self.send(200, {"config": {}, "docs": [{"location": "", "title": "Home", "text": ""}]})
        if host == "status.test" and path == "/" and "status-down" not in m:
            return self.send(200, b"All systems operational")
        return self.send(404, {"code": "not_found"})

    def do_POST(self):
        self.note()
        m, host, path = modes(), self.host(), self.path
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if host == "api.test" and path == "/api/v1/contact":
            if "contact-open" in m:
                return self.send(204, b"")
            if "contact-escape" in m:
                return self.send(200, b'{"code":"\x1b[2Jaccepted"}')
            if "contact-unavailable" in m:
                return self.send(503, {"code": "contact_unavailable", "detail": "The contact form is not set up"})
            return self.send(422, {"code": "challenge_failed", "detail": "Turnstile verification failed"})
        if host == "api.test" and path == "/api/v1/telemetry":
            key = self.headers.get("X-API-Key")
            if key is None:
                if "no-key-open" in m:
                    return self.send(201, {"status": "stored"})
                if "no-key-404" in m:
                    return self.send(404, {"code": "not_found"})
                if "no-key-body-422" in m:
                    return self.send(422, {"code": "validation_failed", "detail": "The request is not valid: temperature: bad",
                                           "errors": [{"loc": ["body", "temperature"], "msg": "bad", "type": "x"}]})
                # the shape backend/app/errors.py gives a missing required header
                return self.send(422, {"code": "validation_failed",
                                       "detail": "The request is not valid: header.x-api-key: Field required",
                                       "errors": [{"loc": ["header", "x-api-key"], "msg": "Field required", "type": "missing"}]})
            if "wrong-key-open" in m:
                return self.send(201, {"status": "stored"})
            return self.send(401, {"code": "device_key_invalid", "detail": "Invalid API key"})
        return self.send(404, {"code": "not_found"})

class Plain(Handler):
    scheme = "http"

    def do_GET(self):
        self.note()
        m = modes()
        if self.host() == "api.test":
            if "no-redirect" in m:
                return self.send(200, {"status": "ok"})
            if "redirect-to-http" in m:
                return self.send(301, b"", [("Location", f"http://{self.host()}{self.path}")])
            if "redirect-other-host" in m:
                return self.send(301, b"", [("Location", "https://parked.example.invalid/")])
            if "redirect-host-prefix" in m:
                # another site whose name starts with this host's name
                return self.send(301, b"", [("Location", f"https://{self.host()}.evil.example/")])
            if "redirect-escape" in m:
                return self.send(301, b"", [("Location", f"https://{self.host()}/\x1b[2Jcleared")])
        self.send(301, b"", [("Location", f"https://{self.host()}{self.path}")])

tls = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
# a client that drops the connection on purpose (an untrusted certificate, a bare handshake) is expected here
tls.handle_error = lambda *args: None
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(f"{work}/{cert}.pem", f"{work}/{cert}.key")
tls.socket = ctx.wrap_socket(tls.socket, server_side=True)
plain = ThreadingHTTPServer(("127.0.0.1", 0), Plain)
with open(f"{work}/ports.tmp", "w") as f:
    f.write(f"{tls.server_address[1]} {plain.server_address[1]}\n")
import os
os.replace(f"{work}/ports.tmp", f"{work}/ports")
threading.Thread(target=plain.serve_forever, daemon=True).start()
tls.serve_forever()
PY

start_stub() {
    [ -n "${stub_pid}" ] && kill "${stub_pid}" 2> /dev/null || true
    rm -f "${work}/ports"
    python3 -I "${work}/stub.py" "${work}" "$1" &
    stub_pid=$!
    for _ in $(seq 1 50); do [ -s "${work}/ports" ] && break; sleep 0.1; done
    [ -s "${work}/ports" ] || fail "the stub server did not start"
    read -r tls_port plain_port < "${work}/ports"
}
mode() { printf '%s\n' "$*" > "${work}/mode"; }

base_args() {
    local n
    run_args=(--cacert "${work}/ca.pem")
    for n in ${names}; do
        run_args+=(--resolve "${n}:${tls_port}:127.0.0.1" --resolve "${n}:${plain_port}:127.0.0.1")
    done
    run_args+=(--api "https://api.test:${tls_port}" --dashboard "https://dashboard.test:${tls_port}"
        --docs "https://docs.test:${tls_port}" --status-page "https://status.test:${tls_port}"
        --providers "google,github"
        --redirect "http://api.test:${plain_port}/status" --redirect "http://dashboard.test:${plain_port}/")
}
# the full run, with any extra arguments after the usual ones
run() {
    base_args
    : > "${work}/requests.log"
    bash "${HERE}/post-launch-check.sh" "${run_args[@]}" "$@" 2>&1
}

# one behaviour broken: the script must exit 1 with exactly one FAIL line, naming $2, whose
# detail matches $3 when it is given
expect_one_fail() {
    local m="$1" label="$2" detail="${3:-}" out code=0
    mode "${m}"
    out="$(run)" || code=$?
    [ "${code}" = "1" ] || fail "${m}: exit ${code}, wanted 1: ${out}"
    [ "$(grep -c '^FAIL' <<< "${out}")" = "1" ] || fail "${m}: wanted exactly one FAIL line: ${out}"
    grep -q "^FAIL  ${label}" <<< "${out}" || fail "${m}: the FAIL line is not '${label}': ${out}"
    if [ -n "${detail}" ]; then
        grep "^FAIL  ${label}" <<< "${out}" | grep -q -- "${detail}" || fail "${m}: the FAIL line does not say '${detail}': ${out}"
    fi
    echo "ok    ${m}: only '${label}' fails${detail:+ (${detail})}"
}

echo "== everything as it should be"
start_stub long
mode ok
out="$(run)" || fail "a healthy stub failed: ${out}"
[ "$(grep -c '^PASS' <<< "${out}")" = "14" ] || fail "wanted 14 PASS lines: ${out}"
grep -qx 'every check passed' <<< "${out}" || fail "the summary of a full run is wrong: ${out}"
echo "ok    14 pass lines and exit 0"

echo "== read only"
# the whole list of requests a healthy run makes: GETs and the three refused POSTs, nothing else
sed -E "s/:(${tls_port}|${plain_port})//" "${work}/requests.log" | sort > "${work}/requests.sorted"
sort > "${work}/requests.wanted" <<'LIST'
GET http://api.test/status
GET http://dashboard.test/
GET https://api.test/
GET https://api.test/api/v1/auth/providers
GET https://api.test/status
GET https://dashboard.test/
GET https://dashboard.test/login
GET https://docs.test/
GET https://docs.test/search/search_index.json
GET https://status.test/
GET https://status.test/
POST https://api.test/api/v1/contact
POST https://api.test/api/v1/telemetry
POST https://api.test/api/v1/telemetry
LIST
diff "${work}/requests.wanted" "${work}/requests.sorted" > "${work}/requests.diff" ||
    fail "the requests of a healthy run differ from the read-only list: $(cat "${work}/requests.diff")"
echo "ok    a run makes 11 GETs and the 3 refused POSTs and nothing else"

echo "== each check fails on its own"
expect_one_fail degraded "API /status is operational"
expect_one_fail model-error "API /status is operational" "anomaly model cannot be loaded"
expect_one_fail one-provider "API lists the sign-in providers" "missing: github"
expect_one_fail contact-open "contact form refuses a missing Turnstile token" "HTTP 204"
expect_one_fail contact-unavailable "contact form refuses a missing Turnstile token" "HTTP 503"
expect_one_fail no-key-open "ingest refuses a request with no key" "HTTP 201"
expect_one_fail no-key-404 "ingest refuses a request with no key" "HTTP 404"
expect_one_fail no-key-body-422 "ingest refuses a request with no key" "HTTP 422"
expect_one_fail wrong-key-open "ingest refuses a wrong key"
expect_one_fail no-search "docs site serves its search index"
expect_one_fail search-html "docs site serves its search index" "Page not found"
expect_one_fail no-csp "dashboard security headers and policy" "missing: Content-Security-Policy"
expect_one_fail csp-no-nonce "dashboard security headers and policy" "missing: CSP 'nonce-"
expect_one_fail csp-framable "dashboard security headers and policy" "missing: CSP frame-ancestors 'none'"
expect_one_fail csp-default-any "dashboard security headers and policy" "missing: CSP default-src 'self'"
expect_one_fail no-hsts "dashboard security headers and policy" "missing: Strict-Transport-Security"
expect_one_fail no-xfo "dashboard security headers and policy" "missing: X-Frame-Options DENY"
expect_one_fail xfo-sameorigin "dashboard security headers and policy" "missing: X-Frame-Options DENY"
expect_one_fail no-nosniff "dashboard security headers and policy" "missing: X-Content-Type-Options nosniff"
expect_one_fail no-referrer "dashboard security headers and policy" "missing: Referrer-Policy"
expect_one_fail status-down "status page answers"
expect_one_fail no-redirect "HTTP redirects to HTTPS: api.test" "200"
expect_one_fail redirect-to-http "HTTP redirects to HTTPS: api.test" "http://api.test/status"
expect_one_fail redirect-other-host "HTTP redirects to HTTPS: api.test" "parked.example.invalid"
expect_one_fail redirect-host-prefix "HTTP redirects to HTTPS: api.test" "https://api.test.evil.example/"

echo "== text from the network cannot reach the terminal as control bytes"
mode redirect-escape
out="$(run)" || true
grep -q $'\x1b' <<< "${out}" && fail "an escape byte from a Location header reached the output"
grep -q 'cleared' <<< "${out}" || fail "the Location line was not printed: ${out}"
echo "ok    an escape byte in a Location header is not printed"
mode providers-escape
out="$(run)" || true
grep -q $'\x1b' <<< "${out}" && fail "an escape byte from the providers body reached the output"
grep -q '^PASS  API lists the sign-in providers .*cleared' <<< "${out}" || fail "the providers body was not printed: ${out}"
echo "ok    an escape byte in the providers body is not printed"
mode contact-escape
out="$(run)" || true
grep -q $'\x1b' <<< "${out}" && fail "an escape byte from a refused body reached the output"
grep -q '^FAIL  contact form refuses a missing Turnstile token *HTTP 200 .*accepted' <<< "${out}" || fail "the contact body was not printed: ${out}"
echo "ok    an escape byte in a body shown on a FAIL line is not printed"

echo "== an API that does not answer"
# every check after the API's still runs and the summary is printed
mode ok
base_args
closed_port="$(python3 -I -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
code=0
out="$(bash "${HERE}/post-launch-check.sh" "${run_args[@]}" --resolve "api.test:${closed_port}:127.0.0.1" \
    --api "https://api.test:${closed_port}" 2>&1)" || code=$?
[ "${code}" = "1" ] || fail "an API that does not answer: exit ${code}, wanted 1: ${out}"
for line in "FAIL  API /status is operational" "FAIL  API lists the sign-in providers" "FAIL  contact form refuses" \
    "FAIL  ingest refuses a request with no key" "FAIL  ingest refuses a wrong key" "PASS  dashboard security headers" \
    "PASS  docs site serves its search index" "PASS  status page answers" "PASS  HTTP redirects to HTTPS: dashboard.test"; do
    grep -q "^${line}" <<< "${out}" || fail "an API that does not answer: no line '${line}': ${out}"
done
grep -q 'check(s) failed' <<< "${out}" || fail "an API that does not answer: no summary: ${out}"
grep -qE '^(cat|head): ' <<< "${out}" && fail "an API that does not answer: stray errors: ${out}"
echo "ok    an API that does not answer fails its own lines and every other check still runs"

echo "== flags"
mode ok
out="$(run --min-days 100)" && fail "a 90 day certificate passed --min-days 100"
[ "$(grep -c '^FAIL  TLS' <<< "${out}")" = "4" ] || fail "--min-days 100: wanted the four TLS lines to fail: ${out}"
echo "ok    --min-days sets how long a certificate must have left"
out="$(run --dashboard-path /nowhere)" && fail "--dashboard-path /nowhere passed"
grep -q "^FAIL  dashboard security headers and policy .*HTTP 404 for https://dashboard.test:${tls_port}/nowhere" <<< "${out}" ||
    fail "--dashboard-path was not used: ${out}"
echo "ok    --dashboard-path sets the page whose headers are checked"
code=0
out="$(bash "${HERE}/post-launch-check.sh" --cacert "${work}/ca.pem" --resolve "docs.test:${tls_port}:127.0.0.1" \
    --docs "https://docs.test:${tls_port}" --redirect "http://docs.test:${plain_port}/" \
    --resolve "docs.test:${plain_port}:127.0.0.1" 2>&1)" || code=$?
[ "${code}" = "0" ] || fail "a docs-only run failed: ${out}"
grep -q '^every check that ran passed (3 skipped)$' <<< "${out}" || fail "a run with skipped checks claims every check passed: ${out}"
echo "ok    a run with skipped checks says so in its summary"

echo "== a certificate near its expiry"
start_stub short
mode ok
if out="$(run)"; then fail "a certificate with 5 days left passed"; fi
[ "$(grep -c '^FAIL  TLS' <<< "${out}")" = "4" ] || fail "wanted the four TLS lines to fail: ${out}"
echo "ok    5 days left fails the TLS line of each name"

echo "== a certificate that is not trusted"
start_stub long
if out="$(bash "${HERE}/post-launch-check.sh" --resolve "api.test:${tls_port}:127.0.0.1" \
    --api "https://api.test:${tls_port}" --redirect "http://127.0.0.1:${plain_port}/" 2>&1)"; then
    fail "an untrusted certificate passed"
fi
grep -q '^FAIL  TLS api.test .*not valid' <<< "${out}" || fail "the untrusted line is wrong: ${out}"
echo "ok    a certificate from an unknown CA fails"

echo "== arguments"
code=0
bash "${HERE}/post-launch-check.sh" > /dev/null 2>&1 || code=$?
[ "${code}" = "2" ] || fail "no base address: exit ${code}, wanted 2"
echo "ok    no base address stops the script with exit 2"
for option in --api --providers --min-days; do
    code=0
    out="$(bash "${HERE}/post-launch-check.sh" --docs https://docs.test "${option}" 2>&1)" || code=$?
    if ! { [ "${code}" = "2" ] && grep -q -- "${option} needs a value" <<< "${out}"; }; then
        fail "${option} with no value: exit ${code}: ${out}"
    fi
done
echo "ok    an option with no value stops the script with exit 2 and says which"
code=0
out="$(bash "${HERE}/post-launch-check.sh" --help 2>&1)" || code=$?
[ "${code}" = "0" ] || fail "--help exited ${code}"
grep -q 'set -euo pipefail' <<< "${out}" && fail "--help prints a line of code"
grep -q -- '--resolve H:P:ADDR' <<< "${out}" || fail "--help leaves out the options: ${out}"
echo "ok    --help prints the whole header and no code"
echo "post-launch-check tests passed"
