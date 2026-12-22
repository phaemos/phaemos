#!/usr/bin/env bash
# checks the public DNS records against the values they should hold (docs/deployment.md,
# Section 8) and prints one pass or fail line per record. It exits 1 when any record is wrong
# or cannot be looked up and 2 when it is called wrongly. It only reads DNS: it changes nothing.
#
#   bash infra/scripts/check-dns.sh --droplet-ip 203.0.113.10 --vercel-ip 198.51.100.7 \
#       --vercel-cname cname.vercel-dns.com --status-cname example.status-host.invalid [--dashboard]
#
# each value can come from the environment instead: DNS_DROPLET_IP, DNS_VERCEL_IP,
# DNS_VERCEL_CNAME, DNS_DOCS_CNAME, DNS_STATUS_CNAME, DNS_DASHBOARD (yes or no), DNS_DOMAIN and
# DNS_RESOLVER. An argument wins over the environment. The targets differ for every deployment,
# so there are no defaults apart from the domain.
#
#   --domain NAME         the apex domain (default phaemos.com)
#   --droplet-ip IP       the droplet's public IPv4 address, for `api`
#   --vercel-ip IP[,IP]   the address or addresses Vercel gives for the apex
#   --vercel-cname NAME   the CNAME target Vercel gives the site's project (www and dashboard)
#   --docs-cname NAME     the CNAME target of the documentation's project (default: --vercel-cname)
#   --status-cname NAME   the CNAME target the status page service gives for `status`
#   --dashboard           check `dashboard` (only when the dashboard has its own address).
#                         Without it `dashboard` must have no record at all
#   --resolver IP         ask this resolver instead of the system's (for example 1.1.1.1)
#
# `api` must also have no AAAA record: the Nginx site opens no IPv6 listener on purpose. Every
# record must be "DNS only" in Cloudflare: a proxied record answers with Cloudflare's addresses.
set -euo pipefail

usage() {
    # the header comment, up to the first line that is not a comment
    awk 'NR == 1 { next } !/^#/ { exit } { sub(/^# ?/, ""); print }' "${BASH_SOURCE[0]}"
}
bad_call() {
    echo "$*" >&2
    echo "run with --help for the options" >&2
    exit 2
}
# yes or no from an environment value. Anything else is a mistake worth stopping for, so a
# typo never turns a check off without a word
yes_no() {
    case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in
        yes | true | 1 | on) echo yes ;;
        "" | no | false | 0 | off) echo no ;;
        *) bad_call "DNS_DASHBOARD takes yes or no, not '$1'" ;;
    esac
}

domain="${DNS_DOMAIN:-phaemos.com}"
droplet_ip="${DNS_DROPLET_IP:-}"
vercel_ip="${DNS_VERCEL_IP:-}"
vercel_cname="${DNS_VERCEL_CNAME:-}"
docs_cname="${DNS_DOCS_CNAME:-}"
status_cname="${DNS_STATUS_CNAME:-}"
dashboard="$(yes_no "${DNS_DASHBOARD:-}")"
resolver="${DNS_RESOLVER:-}"

while [ "$#" -gt 0 ]; do
    case "$1" in
        -h | --help) usage; exit 0 ;;
        --dashboard) dashboard=yes; shift; continue ;;
        --domain | --droplet-ip | --vercel-ip | --vercel-cname | --docs-cname | --status-cname | --resolver)
            [ "$#" -ge 2 ] && [ -n "$2" ] || bad_call "$1 needs a value"
            ;;
        *) bad_call "unknown argument: $1" ;;
    esac
    case "$1" in
        --domain) domain="$2" ;;
        --droplet-ip) droplet_ip="$2" ;;
        --vercel-ip) vercel_ip="$2" ;;
        --vercel-cname) vercel_cname="$2" ;;
        --docs-cname) docs_cname="$2" ;;
        --status-cname) status_cname="$2" ;;
        --resolver) resolver="$2" ;;
    esac
    shift 2
done

# pasted values often carry spaces: they are dropped from the address lists, so the two sides of
# a comparison never differ only in white space
droplet_ip="${droplet_ip//[[:space:]]/}"
vercel_ip="${vercel_ip//[[:space:]]/}"
docs_cname="${docs_cname:-${vercel_cname}}"

missing=()
[ -n "${droplet_ip}" ] || missing+=(--droplet-ip)
[ -n "${vercel_ip}" ] || missing+=(--vercel-ip)
[ -n "${vercel_cname}" ] || missing+=(--vercel-cname)
[ -n "${status_cname}" ] || missing+=(--status-cname)
if [ "${#missing[@]}" -gt 0 ]; then
    bad_call "missing: ${missing[*]} (or the DNS_ environment variables)"
fi
[ -n "${domain}" ] || bad_call "the domain is empty"

is_ipv4() {
    [[ "$1" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]
}
for expected_ip in "${droplet_ip}" ${vercel_ip//,/ }; do
    is_ipv4 "${expected_ip}" || bad_call "'${expected_ip}' is not an IPv4 address"
done
command -v dig > /dev/null || { echo "dig is not installed (dnsutils or bind-tools)" >&2; exit 2; }

# lower case and no trailing dot, so cname.vercel-dns.com. and CNAME.Vercel-DNS.com compare equal
norm() {
    tr '[:upper:]' '[:lower:]' | sed 's/\.$//'
}

# asks for one type of record and sets lookup_records to "TYPE DATA" lines, one per record in the
# answer (an A question on an alias answers with the CNAME and then the target's addresses).
# A lookup that got no answer or an answer other than NOERROR or NXDOMAIN fails and says why in
# lookup_error: dig prints its own errors where the records go, so they must never be read as
# records. An empty answer from a broken resolver proves nothing about the zone
lookup() {
    local type="$1" name="$2" raw rc=0 status
    local args=(+noall +comments +answer +time=3 +tries=2)
    [ -n "${resolver}" ] && args+=("@${resolver}")
    lookup_records=""
    lookup_error=""
    raw="$(dig "${args[@]}" "${type}" "${name}" 2>&1)" || rc=$?
    status="$(sed -n 's/^;; ->>HEADER<<-.* status: \([A-Z]*\),.*/\1/p' <<< "${raw}" | head -n 1)"
    if [ "${rc}" -ne 0 ] || [ -z "${status}" ]; then
        lookup_error="no answer from ${resolver:-the resolver} ($(grep -m 1 '^;;' <<< "${raw}" | sed 's/^;; //' | tr -cd '[:print:]' || true))"
        return 1
    fi
    case "${status}" in
        NOERROR | NXDOMAIN) ;;
        *) lookup_error="the resolver answered ${status}"; return 1 ;;
    esac
    # an empty answer has no record lines at all, so grep finding nothing is not an error
    lookup_records="$({ grep -v '^;' <<< "${raw}" || true; } | awk 'NF >= 5 { print toupper($4), $5 }' | tr -cd '[:print:]\n')"
}
# the data of every record of one type in lookup_records
records_of() {
    awk -v t="$1" '$1 == t { print $2 }' <<< "${lookup_records}"
}

failures=0
pass() { printf 'PASS  %-24s %s\n' "$1" "$2"; }
fail() { printf 'FAIL  %-24s %s\n' "$1" "$2"; failures=$((failures + 1)); }

# an A record: every address returned must be one of the expected ones and the name must not
# be a CNAME
check_a() {
    local name="$1" expected="$2" label alias addresses addr wrong=""
    label="${name} A"
    lookup A "${name}" || { fail "${label}" "lookup failed: ${lookup_error}"; return; }
    alias="$(records_of CNAME | head -n 1 | norm)"
    addresses="$(records_of A | tr '\n' ' ')"
    if [ -n "${alias}" ]; then
        fail "${label}" "is a CNAME to ${alias}, expected an A record with ${expected}"
        return
    fi
    if [ -z "${addresses// /}" ]; then
        fail "${label}" "no record, expected ${expected}"
        return
    fi
    for addr in ${addresses}; do
        [[ ",${expected}," == *",${addr},"* ]] || wrong+="${addr} "
    done
    if [ -n "${wrong}" ]; then
        fail "${label}" "answers ${addresses% }, expected ${expected}"
    else
        pass "${label}" "${addresses% }"
    fi
}

check_cname() {
    local name="$1" expected label answer
    expected="$(printf '%s' "$2" | norm)"
    label="${name} CNAME"
    lookup CNAME "${name}" || { fail "${label}" "lookup failed: ${lookup_error}"; return; }
    answer="$(records_of CNAME | head -n 1 | norm)"
    if [ -z "${answer}" ]; then
        # say what is there instead, if anything, so a wrong type reads as one
        lookup A "${name}" || { fail "${label}" "no CNAME and the A lookup failed: ${lookup_error}"; return; }
        if [ -n "$(records_of A)" ]; then
            fail "${label}" "no CNAME (the name has an A record), expected ${expected}"
        else
            fail "${label}" "no record, expected ${expected}"
        fi
    elif [ "${answer}" != "${expected}" ]; then
        fail "${label}" "points at ${answer}, expected ${expected}"
    else
        pass "${label}" "${answer}"
    fi
}

check_no_aaaa() {
    local name="$1" answer
    lookup AAAA "${name}" || { fail "${name} AAAA" "lookup failed: ${lookup_error}"; return; }
    answer="$(records_of AAAA | tr '\n' ' ')"
    if [ -n "${answer// /}" ]; then
        fail "${name} AAAA" "answers ${answer% }, expected none (the API has no IPv6 listener)"
    else
        pass "${name} AAAA" "none, as intended"
    fi
}

# a name that must not exist: a record left behind for a service that is not set up can be
# claimed by whoever sets that service up next
check_absent() {
    local name="$1" why="$2" found
    lookup CNAME "${name}" || { fail "${name} none" "lookup failed: ${lookup_error}"; return; }
    found="$(records_of CNAME | head -n 1 | norm)"
    if [ -z "${found}" ]; then
        lookup A "${name}" || { fail "${name} none" "lookup failed: ${lookup_error}"; return; }
        found="$(records_of A | head -n 1)"
    fi
    if [ -n "${found}" ]; then
        fail "${name} none" "has a record (${found}), expected none: ${why}"
    else
        pass "${name} none" "no record, as intended"
    fi
}

echo "DNS for ${domain}${resolver:+ (asking ${resolver})}"
check_a "${domain}" "${vercel_ip}"
check_cname "www.${domain}" "${vercel_cname}"
check_a "api.${domain}" "${droplet_ip}"
check_no_aaaa "api.${domain}"
check_cname "docs.${domain}" "${docs_cname}"
check_cname "status.${domain}" "${status_cname}"
if [ "${dashboard}" = "yes" ]; then
    check_cname "dashboard.${domain}" "${vercel_cname}"
else
    check_absent "dashboard.${domain}" "pass --dashboard when the dashboard has its own address or remove the record"
fi

if [ "${failures}" -gt 0 ]; then
    echo "${failures} record(s) wrong" >&2
    exit 1
fi
echo "every record matches"
