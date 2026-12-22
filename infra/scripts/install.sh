#!/usr/bin/env bash
# installs Docker Engine with the compose plugin from Docker's own apt repository, then
# Nginx, Certbot and age. Run it as root, from the same first session that ran harden.sh with
# DEPLOY_SUDO=full (the default sudo rule for the deploy user does not allow it). It is safe
# to run again: apt skips what is installed and the repository files are rewritten identically.
#
#   bash infra/scripts/install.sh --verify-key FILE   checks a key file against the fingerprint and
#                                                     changes nothing (no root needed)
set -euo pipefail

# the primary key fingerprint of "Docker Release (CE deb) <docker@docker.com>", the key that signs
# download.docker.com/linux/ubuntu. If Docker ever rotates it, compare the new value with a
# source other than the download before changing this line.
DOCKER_KEY_FINGERPRINT="9DC858229FC7DD38854AE2D88D81803C0EBFCD88"

# lists the primary keys gpg finds in a file, without importing it, in a throwaway home so no
# keyring changes. Prints the colon listing or fails for a file gpg cannot read
list_keys() {
    local gpg_home rc=0
    gpg_home="$(mktemp -d)"
    GNUPGHOME="${gpg_home}" gpg --batch --show-keys --with-colons "$1" 2> /dev/null || rc=$?
    rm -rf "${gpg_home}"
    return "${rc}"
}

# succeeds only for a listing that holds exactly one primary key whose fingerprint is the one above
check_listing() {
    local listing="$1" what="$2" primaries fingerprint
    primaries="$(grep -c '^pub:' <<< "${listing}" || true)"
    if [ "${primaries}" != "1" ]; then
        echo "REFUSED: ${what} holds ${primaries} primary keys, wanted exactly 1. Nothing was installed." >&2
        return 1
    fi
    # the fpr line straight after the pub line is the primary key's. Later ones are subkeys
    fingerprint="$(awk -F: '/^pub:/ { want = 1; next } want && /^fpr:/ { print $10; exit }' <<< "${listing}")"
    if [ "${fingerprint}" != "${DOCKER_KEY_FINGERPRINT}" ]; then
        echo "REFUSED: Docker's key has fingerprint ${fingerprint:-none}, expected ${DOCKER_KEY_FINGERPRINT}. Nothing was installed." >&2
        return 1
    fi
}

# checks a downloaded key file and, given a second path, writes there the key as gpg itself read
# it. apt parses the keyring with its own looser reader, so a block that gpg skips (and so never
# checks) could still be trusted by apt if the download went into the keyring as it is. Only
# gpg's own export of the checked key is installed and that export is checked again
verify_docker_key() {
    local file="$1" out="${2:-}" listing gpg_home rc=0
    command -v gpg > /dev/null || { echo "gpg is needed to check Docker's key (apt-get install gnupg)" >&2; return 1; }
    if ! listing="$(list_keys "${file}")"; then
        echo "REFUSED: ${file} is not a readable OpenPGP key. Nothing was installed." >&2
        return 1
    fi
    check_listing "${listing}" "the Docker key file" || return 1
    if [ -n "${out}" ]; then
        # import-export parses the file as an import would and writes the result out, with no keyring
        gpg_home="$(mktemp -d)"
        GNUPGHOME="${gpg_home}" gpg --batch --quiet --no-keyring --import-options import-export \
            --armor --import "${file}" > "${out}" 2> /dev/null || rc=$?
        rm -rf "${gpg_home}"
        if [ "${rc}" -ne 0 ] || ! listing="$(list_keys "${out}")"; then
            echo "REFUSED: gpg could not export the checked key. Nothing was installed." >&2
            return 1
        fi
        check_listing "${listing}" "gpg's export of the key" || return 1
    fi
    echo "Docker's key matches the published fingerprint ${DOCKER_KEY_FINGERPRINT}"
}

if [ "${1:-}" = "--verify-key" ]; then
    [ -n "${2:-}" ] || { echo "usage: bash install.sh --verify-key FILE" >&2; exit 2; }
    verify_docker_key "$2"
    exit
fi

DEPLOY_USER="${DEPLOY_USER:-${SUDO_USER:-deploy}}"
# run through `sudo bash` from a root shell, SUDO_USER is root and root must never be the one
# that gets the docker group. The deploy account is the default in that case
if [ "${DEPLOY_USER}" = "root" ]; then
    DEPLOY_USER=deploy
fi

if [ "$(id -u)" -ne 0 ]; then
    echo "run as root (sudo bash install.sh)" >&2
    exit 1
fi

export DEBIAN_FRONTEND=noninteractive
# wait for the apt lock instead of failing while another apt run holds it
APT=(apt-get -o DPkg::Lock::Timeout=300 -y)

echo "== prerequisites"
"${APT[@]}" update
"${APT[@]}" install ca-certificates curl gnupg

echo "== Docker apt repository"
install -m 0755 -d /etc/apt/keyrings
# the key decides which packages apt trusts as Docker's. Root installs them, so a key that
# was swapped in transit or on a mirror must never reach the keyring. It is downloaded to a
# temporary folder and accepted only when it holds exactly one primary key with the
# fingerprint Docker has published for its Linux repositories. What reaches the keyring is
# gpg's own export of that key, never the download. Anything else stops the script with
# nothing installed. DOCKER_KEY_FILE names a local copy instead, which is how
# test-install-key.sh runs this path.
key_dir="$(mktemp -d)"
trap 'rm -rf "${key_dir}"' EXIT
if [ -n "${DOCKER_KEY_FILE:-}" ]; then
    cp "${DOCKER_KEY_FILE}" "${key_dir}/docker.asc"
else
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o "${key_dir}/docker.asc"
fi
verify_docker_key "${key_dir}/docker.asc" "${key_dir}/checked.asc"
install -m 0644 "${key_dir}/checked.asc" /etc/apt/keyrings/docker.asc
# shellcheck disable=SC1091
. /etc/os-release
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
"${APT[@]}" update

echo "== Docker Engine and compose plugin"
"${APT[@]}" install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl enable --now docker
# the docker group is root-equivalent, so it goes to the deploy user only and never to root
if [ "${DEPLOY_USER}" != "root" ] && id "${DEPLOY_USER}" >/dev/null 2>&1; then
    usermod -aG docker "${DEPLOY_USER}"
fi

echo "== Nginx and Certbot"
# the Certbot Nginx plugin is not needed: the site file carries its own TLS settings and
# Certbot only issues and renews the certificate (docs/deployment.md, Section 9)
"${APT[@]}" install nginx certbot
systemctl enable --now nginx
# the stock worker_connections is 768 and each proxied request holds two of them (the client
# and the API), so the site's connection limits could use them all. A larger pool is cheap
if grep -qE '^[[:space:]]*worker_connections[[:space:]]+768;' /etc/nginx/nginx.conf; then
    sed -i -E 's/^([[:space:]]*)worker_connections[[:space:]]+768;/\1worker_connections 4096;/' /etc/nginx/nginx.conf
    nginx -t
    systemctl reload nginx
fi
# a renewed certificate is only used once Nginx has reloaded
install -d -m 755 /etc/letsencrypt/renewal-hooks/deploy
cat > /etc/letsencrypt/renewal-hooks/deploy/phaemos-reload-nginx.sh <<'HOOK'
#!/bin/sh
systemctl reload nginx
HOOK
chmod 755 /etc/letsencrypt/renewal-hooks/deploy/phaemos-reload-nginx.sh

# Nginx makes a new TLS session ticket key at every reload. A weekly reload keeps the life of
# one key short (see ssl_session_tickets in the site file)
cat > /etc/cron.weekly/phaemos-nginx-reload <<'CRON'
#!/bin/sh
systemctl reload nginx
CRON
chmod 755 /etc/cron.weekly/phaemos-nginx-reload

# the web server logs are kept for 14 days and no longer, as the privacy notice says. The rule
# replaces the package's own logrotate file, which keeps weeks of logs
install -m 644 "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/infra/logrotate/phaemos-nginx" /etc/logrotate.d/nginx

echo "== age (backup encryption)"
# backup.sh encrypts every backup with it. Only the public key is ever needed on this machine
"${APT[@]}" install age

docker --version
docker compose version
nginx -v
certbot --version
age --version

echo
echo "done. Log out and back in so the docker group applies to ${DEPLOY_USER}."
if [ -f /var/run/reboot-required ]; then
    echo "a kernel update is waiting: run sudo systemctl reboot, then deploy.sh again if the stack does not come back on its own."
fi
