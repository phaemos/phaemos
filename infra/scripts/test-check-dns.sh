#!/usr/bin/env bash
# tests check-dns.sh against a stand-in `dig` put first on PATH, so no real DNS is asked. The
# stand-in prints what the real dig prints for `+noall +comments +answer`: the header line with
# the status (NOERROR, NXDOMAIN or SERVFAIL), then one tab-separated line per record. An A
# question on an alias answers with the CNAME and then the target's addresses, as a resolver
# does. A resolver that does not answer gives dig's own message and exit 9.
#
#   bash infra/scripts/test-check-dns.sh
set -euo pipefail

# the script reads these, so an operator's own exported values must not change the cases
unset DNS_DOMAIN DNS_DROPLET_IP DNS_VERCEL_IP DNS_VERCEL_CNAME DNS_DOCS_CNAME DNS_STATUS_CNAME DNS_DASHBOARD DNS_RESOLVER

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT
fail() {
    echo "FAIL: $*" >&2
    exit 1
}

mkdir -p "${work}/bin" "${work}/zone"
cat > "${work}/bin/dig" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${DIG_LOG}"
words=()
for arg in "$@"; do
    case "${arg}" in
        +* | @*) ;;
        *) words+=("${arg}") ;;
    esac
done
# the script reads dig's full answer form. Any other form would not match the real tool here
for needed in +noall +comments +answer; do
    [[ " $* " == *" ${needed} "* ]] || { echo "stand-in dig: ${needed} missing from: $*" >&2; exit 64; }
done
type="${words[0]}"
name="${words[1]%.}"
if [ -f "${DIG_ZONE}/TIMEOUT" ]; then
    echo ";; connection timed out; no servers could be reached"
    exit 9
fi
records() {
    [ -f "${DIG_ZONE}/$1 $2" ] || return 0
    while IFS= read -r data; do
        printf '%s.\t\t300\tIN\t%s\t%s\n' "$2" "$1" "${data}"
    done < "${DIG_ZONE}/$1 $2"
}
status=NXDOMAIN
compgen -G "${DIG_ZONE}/* ${name}" > /dev/null && status=NOERROR
[ -f "${DIG_ZONE}/SERVFAIL ${name}" ] && status=SERVFAIL
answer=""
if [ "${status}" = "NOERROR" ]; then
    if [ -f "${DIG_ZONE}/${type} ${name}" ]; then
        answer="$(records "${type}" "${name}")"
    elif [ "${type}" != "CNAME" ] && [ -f "${DIG_ZONE}/CNAME ${name}" ]; then
        target="$(head -n 1 "${DIG_ZONE}/CNAME ${name}")"
        answer="$(records CNAME "${name}")"
        followed="$(records "${type}" "${target%.}")"
        [ -n "${followed}" ] && answer+=$'\n'"${followed}"
    fi
fi
count=0
[ -n "${answer}" ] && count="$(wc -l <<< "${answer}" | tr -d ' ')"
echo ";; Got answer:"
echo ";; ->>HEADER<<- opcode: QUERY, status: ${status}, id: 4242"
echo ";; flags: qr rd ra; QUERY: 1, ANSWER: ${count}, AUTHORITY: 0, ADDITIONAL: 0"
echo
if [ -n "${answer}" ]; then
    echo ";; ANSWER SECTION:"
    printf '%s\n' "${answer}"
    echo
fi
exit 0
STUB
chmod +x "${work}/bin/dig"
export PATH="${work}/bin:${PATH}"
export DIG_ZONE="${work}/zone"
export DIG_LOG="${work}/dig.log"

record() {
    printf '%s\n' "${@:3}" > "${DIG_ZONE}/$1 $2"
}
good_zone() {
    rm -f "${DIG_ZONE}"/*
    record A phaemos.com 198.51.100.7
    record CNAME www.phaemos.com cname.vercel-dns.com.
    record A api.phaemos.com 203.0.113.10
    record CNAME docs.phaemos.com cname.vercel-dns.com.
    record CNAME status.phaemos.com example.status-host.invalid.
    # the targets resolve, as they do on the internet
    record A cname.vercel-dns.com 198.51.100.50
    record A example.status-host.invalid 198.51.100.60
}
with_dashboard() {
    record CNAME dashboard.phaemos.com CNAME.Vercel-DNS.com.
}
targets=(--droplet-ip 203.0.113.10 --vercel-ip 198.51.100.7 --vercel-cname cname.vercel-dns.com --status-cname example.status-host.invalid)
# runs the script with the usual targets plus the given arguments. Sets code and out
run() {
    : > "${DIG_LOG}"
    code=0
    out="$(bash "${HERE}/check-dns.sh" "${targets[@]}" "$@" 2>&1)" || code=$?
}
expect_fail() {
    local what="$1" pattern="$2"
    [ "${code}" = "1" ] || fail "${what}: exit ${code}, wanted 1: ${out}"
    grep -q "${pattern}" <<< "${out}" || fail "${what}: no line matching '${pattern}': ${out}"
    grep -q 'every record matches' <<< "${out}" && fail "${what}: the summary says every record matches"
    return 0
}

echo "== every record matches"
good_zone
run
[ "${code}" = "0" ] || fail "a correct zone failed: ${out}"
[ "$(grep -c '^PASS' <<< "${out}")" = "7" ] || fail "wanted 7 PASS lines: ${out}"
grep -q '^PASS  dashboard.phaemos.com none' <<< "${out}" || fail "without --dashboard the name must be checked for no record: ${out}"
echo "ok    7 pass lines and exit 0, dashboard checked for no record"
with_dashboard
run --dashboard
[ "${code}" = "0" ] || fail "a correct zone with a dashboard failed: ${out}"
[ "$(grep -c '^PASS' <<< "${out}")" = "7" ] || fail "wanted 7 PASS lines: ${out}"
echo "ok    with --dashboard: 7 pass lines (a CNAME in upper case with a trailing dot still matches)"

echo "== the environment instead of arguments"
rm -f "${DIG_ZONE}"/*
record A example.invalid 198.51.100.7
record A example.invalid 198.51.100.8
record CNAME www.example.invalid site.vercel-dns.invalid.
record A api.example.invalid 203.0.113.10
record CNAME docs.example.invalid docs.vercel-dns.invalid.
record CNAME status.example.invalid example.status-host.invalid.
record CNAME dashboard.example.invalid site.vercel-dns.invalid.
: > "${DIG_LOG}"
DNS_DOMAIN=example.invalid DNS_DROPLET_IP=203.0.113.10 DNS_VERCEL_IP=198.51.100.7,198.51.100.8 \
    DNS_VERCEL_CNAME=site.vercel-dns.invalid DNS_DOCS_CNAME=docs.vercel-dns.invalid \
    DNS_STATUS_CNAME=example.status-host.invalid DNS_DASHBOARD=true DNS_RESOLVER=192.0.2.53 \
    bash "${HERE}/check-dns.sh" > "${work}/env.out" 2>&1 || fail "the environment was not read: $(cat "${work}/env.out")"
grep -q '^PASS  dashboard.example.invalid CNAME' "${work}/env.out" || fail "DNS_DASHBOARD=true did not check dashboard: $(cat "${work}/env.out")"
grep -q 'phaemos.com' "${DIG_LOG}" && fail "DNS_DOMAIN was not used for every lookup"
[ "$(grep -vc '@192.0.2.53' "${DIG_LOG}")" = "0" ] || fail "DNS_RESOLVER did not reach every lookup"
echo "ok    every value, the domain, the resolver and DNS_DASHBOARD=true come from the environment"
: > "${DIG_LOG}"
code=0
out="$(DNS_DASHBOARD=maybe bash "${HERE}/check-dns.sh" "${targets[@]}" 2>&1)" || code=$?
if ! { [ "${code}" = "2" ] && grep -q 'DNS_DASHBOARD takes yes or no' <<< "${out}"; }; then
    fail "DNS_DASHBOARD=maybe was not refused: exit ${code}: ${out}"
fi
echo "ok    an unknown DNS_DASHBOARD value is refused"

echo "== addresses"
good_zone
record A api.phaemos.com 192.0.2.99
run
expect_fail "a wrong droplet address" '^FAIL  api.phaemos.com A .*answers 192.0.2.99, expected 203.0.113.10'
[ "$(grep -c '^FAIL' <<< "${out}")" = "1" ] || fail "one wrong record gave more than one FAIL: ${out}"
echo "ok    a wrong address fails on its own line and the rest pass"
good_zone
record A api.phaemos.com 203.0.113.1
run
expect_fail "a near miss (203.0.113.1 for 203.0.113.10)" '^FAIL  api.phaemos.com A .*answers 203.0.113.1, expected'
echo "ok    an address that is a prefix of the right one fails"
good_zone
record A api.phaemos.com 203.0.113.10 192.0.2.99
run
expect_fail "the right address beside a wrong one" '^FAIL  api.phaemos.com A .*answers 203.0.113.10 192.0.2.99'
echo "ok    a wrong address beside the right one fails"
good_zone
record A api.phaemos.com 198.51.100.200 198.51.100.201
run
expect_fail "a proxied api record" '^FAIL  api.phaemos.com A'
echo "ok    a proxied record (other addresses only) fails"
good_zone
record A phaemos.com 198.51.100.7 198.51.100.8
run --vercel-ip 198.51.100.7,198.51.100.8
[ "${code}" = "0" ] || fail "a list of two apex addresses failed: ${out}"
run --vercel-ip '198.51.100.7, 198.51.100.8'
[ "${code}" = "0" ] || fail "a list with a space after the comma failed: ${out}"
good_zone
run --droplet-ip '203.0.113.10 '
[ "${code}" = "0" ] || fail "a droplet address with a trailing space failed: ${out}"
echo "ok    an address list matches and pasted spaces are ignored"
run --droplet-ip 203.0.113
[ "${code}" = "2" ] || fail "an expected value that is not an address was accepted: exit ${code}"
echo "ok    an expected value that is not an IPv4 address is refused"

echo "== missing records"
good_zone
rm -f "${DIG_ZONE}/CNAME status.phaemos.com"
run
expect_fail "a missing status record" '^FAIL  status.phaemos.com CNAME .*no record, expected example.status-host.invalid'
echo "ok    a missing CNAME fails"
good_zone
rm -f "${DIG_ZONE}/A api.phaemos.com"
run
expect_fail "a missing api record" '^FAIL  api.phaemos.com A .*no record, expected 203.0.113.10'
echo "ok    a missing A record fails"
good_zone
rm -f "${DIG_ZONE}/A phaemos.com"
run
expect_fail "a missing apex record" '^FAIL  phaemos.com A .*no record, expected 198.51.100.7'
echo "ok    a missing apex fails"

echo "== wrong types and targets"
good_zone
record CNAME www.phaemos.com other-target.example.invalid.
run
expect_fail "www pointing at another target" '^FAIL  www.phaemos.com CNAME .*points at other-target.example.invalid, expected cname.vercel-dns.com'
echo "ok    a CNAME to the wrong target fails"
good_zone
rm -f "${DIG_ZONE}/A api.phaemos.com"
record CNAME api.phaemos.com host.target.invalid.
record A host.target.invalid 203.0.113.10
run
expect_fail "an alias for api that resolves to the droplet" '^FAIL  api.phaemos.com A .*is a CNAME to host.target.invalid, expected an A record'
echo "ok    an alias where an address record belongs fails, even when it resolves to the right address"
good_zone
rm -f "${DIG_ZONE}/CNAME docs.phaemos.com"
record A docs.phaemos.com 198.51.100.8
run
expect_fail "an address record for docs" '^FAIL  docs.phaemos.com CNAME .*no CNAME (the name has an A record)'
echo "ok    an address record where an alias belongs fails"
good_zone
record AAAA api.phaemos.com 2001:db8::1
run
expect_fail "an AAAA record on api" '^FAIL  api.phaemos.com AAAA .*answers 2001:db8::1'
echo "ok    an AAAA record on api fails"

echo "== the documentation's own Vercel target"
good_zone
record CNAME docs.phaemos.com docs-project.vercel-dns.invalid.
run
expect_fail "docs on its own target without --docs-cname" '^FAIL  docs.phaemos.com CNAME .*points at docs-project.vercel-dns.invalid'
run --docs-cname docs-project.vercel-dns.invalid
[ "${code}" = "0" ] || fail "docs on its own target with --docs-cname failed: ${out}"
grep -q '^PASS  www.phaemos.com CNAME *cname.vercel-dns.com' <<< "${out}" || fail "www must still use --vercel-cname: ${out}"
echo "ok    --docs-cname checks docs and www keeps --vercel-cname"

echo "== dashboard"
good_zone
run --dashboard
expect_fail "a missing dashboard record with --dashboard" '^FAIL  dashboard.phaemos.com CNAME .*no record'
with_dashboard
run
expect_fail "a dashboard record without --dashboard" '^FAIL  dashboard.phaemos.com none .*has a record'
echo "ok    dashboard must exist with --dashboard and must not exist without it"
good_zone
record A dashboard.phaemos.com 198.51.100.99
run
expect_fail "a leftover dashboard A record" '^FAIL  dashboard.phaemos.com none .*has a record (198.51.100.99)'
echo "ok    a leftover dashboard address record fails without --dashboard"
# the takeover case: an alias whose target nobody holds any more. The target has no record of
# its own, so only the CNAME lookup can see it
good_zone
record CNAME dashboard.phaemos.com gone-project.vercel-dns.invalid.
run
expect_fail "a leftover dashboard CNAME to a target that does not resolve" '^FAIL  dashboard.phaemos.com none .*has a record (gone-project.vercel-dns.invalid)'
echo "ok    a leftover dashboard alias whose target does not resolve fails"
good_zone
: > "${DIG_LOG}"
code=0
out="$(DNS_DASHBOARD=no bash "${HERE}/check-dns.sh" "${targets[@]}" 2>&1)" || code=$?
[ "${code}" = "0" ] || fail "DNS_DASHBOARD=no on a zone without dashboard: exit ${code}: ${out}"
grep -q '^PASS  dashboard.phaemos.com none' <<< "${out}" || fail "DNS_DASHBOARD=no did not check dashboard for no record: ${out}"
with_dashboard
code=0
out="$(DNS_DASHBOARD=no bash "${HERE}/check-dns.sh" "${targets[@]}" 2>&1)" || code=$?
expect_fail "a dashboard record with DNS_DASHBOARD=no" '^FAIL  dashboard.phaemos.com none .*has a record'
echo "ok    DNS_DASHBOARD=no, the documented value, checks dashboard for no record"

echo "== lookups that fail"
good_zone
: > "${DIG_ZONE}/TIMEOUT"
run
expect_fail "a resolver that does not answer" 'lookup failed: no answer from the resolver (connection timed out'
grep -q '^PASS' <<< "${out}" && fail "a resolver that does not answer still gave a PASS line: ${out}"
grep -q 'is a CNAME to' <<< "${out}" && fail "dig's error was read as a record: ${out}"
echo "ok    a resolver that does not answer fails every line and is never read as a record"
good_zone
: > "${DIG_ZONE}/SERVFAIL api.phaemos.com"
run
expect_fail "SERVFAIL on api" '^FAIL  api.phaemos.com AAAA .*the resolver answered SERVFAIL'
grep -q '^PASS  api.phaemos.com' <<< "${out}" && fail "a SERVFAIL for api still passed a check: ${out}"
echo "ok    SERVFAIL fails, the AAAA check included"

echo "== options"
good_zone
run --resolver 192.0.2.53
[ "${code}" = "0" ] || fail "a correct zone failed with --resolver: ${out}"
[ "$(wc -l < "${DIG_LOG}" | tr -d ' ')" -ge 6 ] || fail "too few lookups were made"
[ "$(grep -vc '@192.0.2.53' "${DIG_LOG}")" = "0" ] || fail "--resolver did not reach every lookup: $(cat "${DIG_LOG}")"
grep -q '(asking 192.0.2.53)' <<< "${out}" || fail "the resolver is not named in the output"
run
grep -q '@' "${DIG_LOG}" && fail "a resolver was passed without --resolver"
echo "ok    --resolver reaches every lookup and nothing is passed without it"
rm -f "${DIG_ZONE}"/*
record A example.invalid 198.51.100.7
record CNAME www.example.invalid cname.vercel-dns.com.
record A api.example.invalid 203.0.113.10
record CNAME docs.example.invalid cname.vercel-dns.com.
record CNAME status.example.invalid example.status-host.invalid.
run --domain example.invalid
[ "${code}" = "0" ] || fail "--domain example.invalid failed on its own zone: ${out}"
grep -q 'phaemos.com' "${DIG_LOG}" && fail "--domain was not used for every lookup"
echo "ok    --domain sets every name looked up"
run --help
if ! { [ "${code}" = "0" ] && grep -q -- '--droplet-ip IP' <<< "${out}"; }; then
    fail "--help did not print the usage with exit 0: exit ${code}"
fi
echo "ok    --help prints the usage and exits 0"

echo "== calling it wrongly"
: > "${DIG_LOG}"
code=0
out="$(bash "${HERE}/check-dns.sh" --droplet-ip 203.0.113.10 2>&1)" || code=$?
[ "${code}" = "2" ] || fail "missing targets: exit ${code}, wanted 2"
grep -q '^missing: --vercel-ip --vercel-cname --status-cname' <<< "${out}" || fail "the missing line is wrong: ${out}"
[ -s "${DIG_LOG}" ] && fail "lookups were made although targets were missing"
echo "ok    missing targets stop the script with exit 2 before any lookup"
for option in --resolver --droplet-ip --domain --docs-cname; do
    run "${option}"
    if ! { [ "${code}" = "2" ] && grep -q -- "${option} needs a value" <<< "${out}"; }; then
        fail "${option} with no value: exit ${code}: ${out}"
    fi
done
# an empty value must not fall back quietly: an empty --docs-cname would take --vercel-cname and
# an empty --resolver would ask the system resolver
for option in --domain --droplet-ip --vercel-ip --vercel-cname --docs-cname --status-cname --resolver; do
    run "${option}" ''
    if [ "${code}" != "2" ] || ! grep -q -- "^${option} needs a value" <<< "${out}"; then
        fail "an empty ${option} was not refused by name: exit ${code}: ${out}"
    fi
    if [ -s "${DIG_LOG}" ]; then fail "an empty ${option} still made lookups"; fi
done
echo "ok    an option with no value or an empty one stops the script with exit 2 and says which"
mkdir "${work}/nodig"
for tool in bash sed tr awk grep head wc; do
    ln -s "$(command -v "${tool}")" "${work}/nodig/${tool}"
done
code=0
out="$(PATH="${work}/nodig" bash "${HERE}/check-dns.sh" "${targets[@]}" 2>&1)" || code=$?
if ! { [ "${code}" = "2" ] && grep -q 'dig is not installed' <<< "${out}"; }; then
    fail "no dig: exit ${code}: ${out}"
fi
echo "ok    without dig the script stops with exit 2"
echo "check-dns tests passed"
