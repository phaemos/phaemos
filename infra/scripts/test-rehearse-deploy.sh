#!/usr/bin/env bash
# tests the parts of rehearse-deploy.sh that decide what it removes and what it claims: the
# state file, --down, the refusal to run over an existing stack, --static leaving a kept stack
# alone, the teardown's own check of what is left and the env file mode line. The script runs
# from a throwaway git repository with a stand-in for docker first on PATH, so no container,
# volume or network is touched. The full rehearsal itself is a real deploy and runs by hand.
#
#   bash infra/scripts/test-rehearse-deploy.sh
set -euo pipefail

[ "${BASH_VERSINFO[0]}" -ge 4 ] || { echo "FAIL: run this test with bash 4 or later" >&2; exit 1; }
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "${HERE}/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT
fail() {
    echo "FAIL: $*" >&2
    exit 1
}

# a stand-in for docker: logs every call, fails every call with FAKE_DOCKER_FAIL=yes and reports
# one container of the project with FAKE_EXISTING=yes
stub="${work}/bin"
mkdir "${stub}"
cat > "${stub}/docker" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "${FAKE_LOG}"
[ "${FAKE_DOCKER_FAIL:-}" = "yes" ] && exit 1
case "$*" in
    "ps -aq"*) [ "${FAKE_EXISTING:-}" = "yes" ] && echo 0123456789ab ;;
esac
exit 0
STUB
chmod +x "${stub}/docker"

# the throwaway checkout: the files the rehearsal copies and runs for --static
repo="${work}/repo"
for path in infra/scripts/rehearse-deploy.sh infra/scripts/render-cors.sh infra/scripts/lib.sh infra/docker-compose.prod.yml \
    infra/nginx/api.phaemos.com.conf backend/.env.example; do
    mkdir -p "${repo}/$(dirname "${path}")"
    cp "${SRC}/${path}" "${repo}/${path}"
done
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.org GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.org
git -C "${repo}" init -q -b main
git -C "${repo}" add -A
git -C "${repo}" -c core.hooksPath=/dev/null commit -q -m rehearsal
state="${repo}/.git/phaemos-rehearsal.dir"
tmp="${work}/tmp"
mkdir "${tmp}"
log="${work}/docker.log"

# runs the rehearsal with VAR=value settings, then the arguments after --. Sets code and out
rehearse() {
    local settings=()
    while [ "$1" != "--" ]; do settings+=("$1"); shift; done
    shift
    : > "${log}"
    code=0
    out="$(env PATH="${stub}:${PATH}" TMPDIR="${tmp}" FAKE_LOG="${log}" "${settings[@]}" \
        "${RUN_BASH:-${BASH}}" "${repo}/infra/scripts/rehearse-deploy.sh" "$@" 2>&1)" || code=$?
}
# a folder exactly as the rehearsal makes one
kept_dir() {
    local dir
    dir="$(mktemp -d "${tmp}/phaemos-rehearsal.XXXXXX")"
    : > "${dir}/.phaemos-rehearsal"
    printf 'SECRET=x\n' > "${dir}/kept.env"
    mkdir -p "${dir}/repo/infra" "${dir}/repo/backend"
    cp "${repo}/infra/docker-compose.prod.yml" "${dir}/repo/infra/"
    : > "${dir}/repo/backend/.env"
    printf '%s' "${dir}"
}
removed_anything() { grep -qE '^(rm |volume rm|network rm|image rm|compose .* down)' "${log}"; }

echo "== --static leaves a kept stack alone"
kept="$(kept_dir)"
printf '%s\n' "${kept}" > "${state}"
rehearse -- --static
[ "${code}" = "0" ] || fail "--static exited ${code}: ${out}"
[ "$(cat "${state}")" = "${kept}" ] || fail "--static changed or removed the state file of a kept stack"
[ -f "${kept}/kept.env" ] || fail "--static removed the kept stack's folder"
removed_anything && fail "--static removed Docker objects: $(grep -E '^(rm |volume rm|network rm|image rm)' "${log}" | head -n 3)"
grep -q 'ps -aq' "${log}" && fail "--static swept the project's label"
echo "ok    --static touches neither the state file, the kept folder nor any Docker object"
grep -q "copy of this checkout in ${tmp}/phaemos-rehearsal\." <<< "${out}" || fail "--static did not make its folder under TMPDIR: $(head -n 1 <<< "${out}")"
[ "$(find "${tmp}" -maxdepth 1 -name 'phaemos-rehearsal.*' | wc -l | tr -d ' ')" = "1" ] || fail "--static left its own folder behind"
echo "ok    --static makes its folder under TMPDIR and removes it"

# the mode line under each stat this computer has: GNU stat (Linux, Homebrew's gstat) and BSD
# stat (macOS) take different options
flavours=0
for candidate in gstat /usr/bin/stat /bin/stat; do
    real_stat="$(command -v "${candidate}" || true)"
    [ -n "${real_stat}" ] || continue
    flavour_dir="${work}/stat-$(basename "$(dirname "${real_stat}")")-$(basename "${real_stat}")"
    [ -d "${flavour_dir}" ] && continue
    mkdir "${flavour_dir}"
    ln -s "${real_stat}" "${flavour_dir}/stat"
    rehearse "PATH=${flavour_dir}:${stub}:${PATH}" -- --static
    [ "${code}" = "0" ] || fail "--static with ${real_stat} exited ${code}: ${out}"
    mode_lines="$(grep -c 'backend/.env written with mode' <<< "${out}" || true)"
    [ "${mode_lines}" = "1" ] || fail "with ${real_stat} the mode line was printed ${mode_lines} times"
    grep -qx 'backend/.env written with mode 600' <<< "${out}" ||
        fail "with ${real_stat} the mode line is not one clean line: $(grep -A 6 'written with mode' <<< "${out}")"
    echo "ok    the env file mode prints as one line with ${real_stat}"
    flavours=$((flavours + 1))
done
[ "${flavours}" -ge 1 ] || fail "no stat program was found"

echo "== a full run never starts over an existing stack"
rehearse --
[ "${code}" = "2" ] || fail "a full run with a kept stack recorded exited ${code}, wanted 2: ${out}"
grep -q 'Remove it first' <<< "${out}" || fail "the refusal does not say what to do: ${out}"
[ -f "${kept}/kept.env" ] && [ "$(cat "${state}")" = "${kept}" ] || fail "the refused run touched the kept stack"
removed_anything && fail "the refused run removed Docker objects"
echo "ok    a full run refuses while a kept stack is recorded"
mv "${state}" "${work}/state.saved"
rehearse FAKE_EXISTING=yes --
[ "${code}" = "2" ] || fail "a full run with a project container present exited ${code}, wanted 2: ${out}"
removed_anything && fail "the refused run removed Docker objects"
[ -e "${state}" ] && fail "the refused run wrote a state file"
echo "ok    a full run refuses while a container of the project exists"
# a CI runner keeps bash and docker in one folder (/usr/bin): the bash's folder must not put that
# docker ahead of the one on PATH
beside="${work}/beside"
mkdir "${beside}"
ln -s "${BASH}" "${beside}/bash"
printf '#!/bin/sh\nexit 0\n' > "${beside}/docker"
chmod +x "${beside}/docker"
RUN_BASH="${beside}/bash" rehearse FAKE_EXISTING=yes --
[ "${code}" = "2" ] || fail "a docker beside the bash was used in place of the one on PATH: exit ${code}: ${out}"
echo "ok    a docker beside the bash does not shadow the one on PATH"
mv "${work}/state.saved" "${state}"

echo "== --down removes only a folder the rehearsal made"
decoy="${work}/decoy"
mkdir "${decoy}"
printf 'keep me\n' > "${decoy}/file"
# even with the marker in it, a folder with another name is not the rehearsal's
: > "${decoy}/.phaemos-rehearsal"
printf '%s\n' "${decoy}" > "${state}"
rehearse -- --down
[ -f "${decoy}/file" ] || fail "--down removed a folder the rehearsal did not make"
grep -q 'left .* alone' <<< "${out}" || fail "--down did not say it left the folder alone: ${out}"
echo "ok    --down leaves a folder with another name alone"
fake="${tmp}/phaemos-rehearsal.planted"
mkdir "${fake}"
printf 'keep me\n' > "${fake}/file"
printf '%s\n' "${fake}" > "${state}"
rehearse -- --down
[ -f "${fake}/file" ] || fail "--down removed a folder with the right name and no marker"
echo "ok    --down leaves a folder with no marker alone"
ln -s "${kept}" "${tmp}/phaemos-rehearsal.link"
printf '%s\n' "${tmp}/phaemos-rehearsal.link" > "${state}"
rehearse -- --down
[ -f "${kept}/kept.env" ] || fail "--down followed a link to a rehearsal folder"
rm "${tmp}/phaemos-rehearsal.link"
echo "ok    --down does not follow a link"

printf '%s\n' "${kept}" > "${state}"
rehearse -- --down
[ "${code}" = "0" ] || fail "--down of a kept stack exited ${code}: ${out}"
[ -e "${kept}" ] && fail "--down did not remove the kept folder"
[ -e "${state}" ] && fail "--down did not remove the state file"
grep -q 'compose -p phaemos-rehearsal' "${log}" || fail "--down did not run compose down for the kept stack"
grep -q 'is left' <<< "${out}" || fail "--down did not report what is left: ${out}"
echo "ok    --down removes a kept stack's folder and state file"

echo "== the teardown reports what is really left"
rehearse FAKE_DOCKER_FAIL=yes -- --down
[ "${code}" != "0" ] || fail "--down passed although every docker call failed: ${out}"
grep -q 'could not ask Docker' <<< "${out}" || fail "--down did not say Docker could not answer: ${out}"
grep -q 'no container, volume, network or image' <<< "${out}" && fail "--down claimed a clean machine it had not seen"
echo "ok    --down fails when Docker cannot answer"
rehearse FAKE_EXISTING=yes -- --down
[ "${code}" != "0" ] || fail "--down passed although a container is left: ${out}"
grep -q 'LEFT BEHIND: 1 container' <<< "${out}" || fail "--down did not name what is left: ${out}"
echo "ok    --down fails and names what is left"

echo "== bash 3"
if [ -x /bin/bash ] && [ "$(/bin/bash -c 'echo "${BASH_VERSINFO[0]}"')" -lt 4 ]; then
    code=0
    out="$(env PATH="${stub}:/usr/bin:/bin" TMPDIR="${tmp}" FAKE_LOG="${log}" /bin/bash "${repo}/infra/scripts/rehearse-deploy.sh" --static 2>&1)" || code=$?
    [ "${code}" = "2" ] || fail "bash 3 exited ${code}, wanted 2: ${out}"
    grep -q 'bash 4 or later is needed' <<< "${out}" || fail "bash 3 was not told why: ${out}"
    echo "ok    bash 3 stops at once with the reason"
else
    echo "skip  bash 3: /bin/bash here is bash 4 or later, so the refusal cannot be shown"
fi
echo "rehearsal script checks passed"
