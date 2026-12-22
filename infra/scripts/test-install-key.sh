#!/usr/bin/env bash
# tests the check install.sh makes on Docker's apt key before it trusts it. Run it anywhere: it
# uses `install.sh --verify-key`, which reads a file and changes nothing, then runs the install
# path itself with stand-ins for id, apt-get, curl and install first on PATH, so nothing on this
# computer changes and the test sees exactly which bytes would reach /etc/apt/keyrings.
#
#   bash infra/scripts/test-install-key.sh
#
# the refusals use keys made here in a throwaway gpg home. The cases with Docker's real key need
# a copy: DOCKER_KEY_FILE names a local one, otherwise it is downloaded. With neither the test
# fails, so a run with no network can never pass with half its cases left out.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
work="$(mktemp -d)"
export GNUPGHOME="${work}/gnupg"
cleanup() {
    gpgconf --homedir "${GNUPGHOME}" --kill all > /dev/null 2>&1 || true
    rm -rf "${work}"
}
trap cleanup EXIT
fail() {
    echo "FAIL: $*" >&2
    exit 1
}
verify() {
    bash "${HERE}/install.sh" --verify-key "$1"
}

mkdir -m 700 "${GNUPGHOME}"
make_key() {
    gpg --batch --quiet --pinentry-mode loopback --passphrase '' \
        --quick-generate-key "$1" ed25519 sign never 2> /dev/null
    gpg --batch --armor --export "$1"
}
make_key 'Not Docker <not-docker@example.invalid>' > "${work}/other.asc"
make_key 'Second <second@example.invalid>' > "${work}/second.asc"

# stand-ins for the install path. install copies the key it is given to installed.asc and then
# stops the script, so nothing after the keyring step runs. curl must never be reached because
# DOCKER_KEY_FILE is always set here
stub="${work}/bin"
mkdir "${stub}"
cat > "${stub}/id" <<'STUB'
#!/usr/bin/env bash
[ "${1:-}" = "-u" ] && { echo 0; exit 0; }
exit 1
STUB
cat > "${stub}/apt-get" <<'STUB'
#!/usr/bin/env bash
exit 0
STUB
cat > "${stub}/curl" <<'STUB'
#!/usr/bin/env bash
echo "curl was called" >&2
exit 7
STUB
cat > "${stub}/install" <<'STUB'
#!/usr/bin/env bash
for last in "$@"; do :; done
if [ "${last}" = "/etc/apt/keyrings/docker.asc" ]; then
    cp "${@: -2:1}" "${INSTALLED}"
    exit 99
fi
exit 0
STUB
chmod +x "${stub}"/*

# runs install.sh with a key file and sets ran_code. installed.asc exists afterwards only when
# the script reached the keyring step
run_install() {
    rm -f "${work}/installed.asc"
    ran_code=0
    PATH="${stub}:${PATH}" INSTALLED="${work}/installed.asc" DOCKER_KEY_FILE="$1" \
        bash "${HERE}/install.sh" > "${work}/install.log" 2>&1 || ran_code=$?
}
# the installed file must hold Docker's key alone, as gpg reads it
installed_is_docker_only() {
    local listing
    [ -f "${work}/installed.asc" ] || return 1
    [ "$(grep -c -- '-----BEGIN' "${work}/installed.asc")" = "1" ] || return 1
    listing="$(GNUPGHOME="${work}/show" gpg --batch --show-keys --with-colons "${work}/installed.asc" 2> /dev/null)" || return 1
    [ "$(grep -c '^pub:' <<< "${listing}")" = "1" ] || return 1
    grep -q '^fpr:::::::::9DC858229FC7DD38854AE2D88D81803C0EBFCD88:' <<< "${listing}"
}
mkdir -m 700 "${work}/show"

echo "== refusals"
if out="$(verify "${work}/other.asc" 2>&1)"; then fail "a key with another fingerprint was accepted"; fi
grep -q 'REFUSED: Docker.s key has fingerprint' <<< "${out}" || fail "the refusal does not name the fingerprint: ${out}"
echo "ok    a key with another fingerprint is refused"

printf 'this is not a key\n' > "${work}/garbage.asc"
if verify "${work}/garbage.asc" > /dev/null 2>&1; then fail "a file that is not a key was accepted"; fi
echo "ok    a file that is not a key is refused"

: > "${work}/empty.asc"
if verify "${work}/empty.asc" > /dev/null 2>&1; then fail "an empty file was accepted"; fi
echo "ok    an empty file is refused"

real="${DOCKER_KEY_FILE:-}"
if [ -z "${real}" ]; then
    curl -fsSL --max-time 20 https://download.docker.com/linux/ubuntu/gpg -o "${work}/docker.asc" 2> /dev/null ||
        fail "Docker's key could not be downloaded. Set DOCKER_KEY_FILE to a local copy of https://download.docker.com/linux/ubuntu/gpg"
    real="${work}/docker.asc"
fi
[ -s "${real}" ] || fail "DOCKER_KEY_FILE ${real} is missing or empty"

# Docker's real key with a second primary key added: the right fingerprint is in it, but so is
# a key apt would also trust
cat "${real}" "${work}/second.asc" > "${work}/two.asc"
if out="$(verify "${work}/two.asc" 2>&1)"; then fail "a file with two primary keys was accepted"; fi
grep -q 'holds 2 primary keys' <<< "${out}" || fail "the refusal does not count the keys: ${out}"
echo "ok    Docker's key with a second key added is refused"

echo "== Docker's key"
verify "${real}" > /dev/null || fail "Docker's own key was refused"
echo "ok    Docker's own key passes"

echo "== the install path"
run_install "${real}"
[ "${ran_code}" = "99" ] || fail "Docker's own key did not reach the keyring step (exit ${ran_code}): $(cat "${work}/install.log")"
installed_is_docker_only || fail "the keyring did not get Docker's key alone"
grep -q 'curl was called' "${work}/install.log" && fail "curl ran although DOCKER_KEY_FILE was set"
echo "ok    Docker's own key is installed"

for bad in other garbage empty two; do
    run_install "${work}/${bad}.asc"
    [ "${ran_code}" = "1" ] || fail "${bad}: install.sh exited ${ran_code}, wanted 1: $(cat "${work}/install.log")"
    [ -f "${work}/installed.asc" ] && fail "${bad}: a refused key reached the keyring"
    grep -q 'REFUSED' "${work}/install.log" || fail "${bad}: no REFUSED line: $(cat "${work}/install.log")"
done
echo "ok    a refused key never reaches the keyring (4 shapes)"

# a second key in an armour block gpg does not recognise (the header line has a stray byte after
# it), so gpg skips it and counts one key while apt's own reader would still take it. The
# keyring must get gpg's export of the checked key and none of the smuggled bytes
{
    cat "${real}"
    sed '1s/.*/-----BEGIN PGP PUBLIC KEY BLOCK-----x/' "${work}/second.asc"
} > "${work}/smuggled.asc"
smuggled_line="$(sed -n '3p' "${work}/second.asc")"
[ -n "${smuggled_line}" ] || fail "the test key has no body line to look for"
run_install "${work}/smuggled.asc"
if [ "${ran_code}" = "99" ]; then
    installed_is_docker_only || fail "a smuggled key block changed what reached the keyring"
    grep -qF -- "${smuggled_line}" "${work}/installed.asc" && fail "the smuggled key's bytes reached the keyring"
    grep -q 'BLOCK-----x' "${work}/installed.asc" && fail "the smuggled armour header reached the keyring"
    echo "ok    a key block gpg skips never reaches the keyring"
elif [ "${ran_code}" = "1" ] && [ ! -f "${work}/installed.asc" ]; then
    echo "ok    a key block gpg skips never reaches the keyring (the file was refused)"
else
    fail "smuggled: install.sh exited ${ran_code}: $(cat "${work}/install.log")"
fi
echo "install key checks passed"
