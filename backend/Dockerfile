# the base image is pinned by digest as well as tag, so a changed or poisoned tag cannot reach
# the build. The pin also freezes the base's Debian packages, so their security fixes arrive only
# with a new digest: Dependabot proposes one monthly. To refresh it by hand:
# docker buildx imagetools inspect python:3.12-slim prints the current digest. Put it here, build
# and release it as a signed tag (docs/deployment.md, Section 6)
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

# the webhook address check relies on the ipaddress module's is_global tables as fixed in
# Python 3.12.4 (6to4 and several reserved ranges were wrong before). The 3.12-slim tag follows
# the latest patch and this line stops a build on an older cached base.
RUN python -c "import sys; assert sys.version_info >= (3, 12, 4), sys.version"

WORKDIR /app

# the production image installs requirements.lock, which pins every package and every
# indirect package with hashes, with --require-hashes. The development compose file passes
# REQUIREMENTS=requirements-dev.txt, which adds the test and plotting packages for `make test`
# and is installed without hashes. Refresh the lock with infra/scripts/lock-requirements.sh
# after any change to requirements.txt
ARG REQUIREMENTS=requirements.lock
COPY requirements.txt requirements.lock requirements-dev.txt ./
RUN if [ "${REQUIREMENTS}" = "requirements.lock" ]; then \
        pip install --no-cache-dir --require-hashes -r requirements.lock; \
    else \
        pip install --no-cache-dir -r "${REQUIREMENTS}"; \
    fi

# the API runs as an unprivileged user. The folders it writes to (uploaded firmware and the trained model) are
# created here and owned by that user, so a new named volume mounted over them starts with the right owner. A
# volume that already exists keeps its old owner: see "Run the API as an unprivileged user" in docs/deployment.md
RUN useradd --system --uid 10001 --user-group --no-create-home phaemos \
 && mkdir -p /var/lib/phaemos/firmware /var/lib/phaemos/model /app/firmware_uploads /app/ml \
 && chown -R phaemos:phaemos /var/lib/phaemos /app/firmware_uploads /app/ml

COPY --chown=phaemos:phaemos . .

# hadolint's DL3066 asks for a numeric id in case the name does not resolve. It resolves: the user is made
# above in this image with the fixed uid 10001, which the prod compose file's tmpfs mounts also use.
# hadolint ignore=DL3066
USER phaemos

EXPOSE 8000

# no HEALTHCHECK on purpose (an image scanner reports that as a low finding, DS-0026 in trivy). The
# production Compose file gives the API its own check and deploy.sh waits on it. A check written
# here would also be inherited by the one-shot schema job and the test containers, which run this
# image without listening on port 8000 and could never pass it. Anyone who runs the image another
# way, such as the copy published to ghcr.io/phaemos/phaemos-backend, adds a check of their own.

# uvicorn flags, each checked against the pinned uvicorn's own option list:
#   --no-access-log             stops the request line of ordinary requests. It does NOT stop the
#                               connection line uvicorn writes for a live socket. app/logging_config.py
#                               filters query strings out of that line, which is what keeps a token
#                               in a socket address out of the container log.
#   --no-server-header          stops the Server: uvicorn header, which tells a stranger what is running.
#   --ws-max-size 8192          a socket client never needs to send more than the 4096 character auth
#                               frame, so a bigger message is refused before it is read into memory
#                               (the default is 16 MB a message).
#   --ws-per-message-deflate false
#                               a compressed frame can expand about 1000 times, so 15 MB cost the sender
#                               a few kilobytes. Dashboard sockets do not need compression.
#   --limit-concurrency 150     past this many open connections and running requests uvicorn answers 503
#                               instead of taking more. The container is capped at 384 MB and the database
#                               pool holds 15 connections, so roughly 100 idle sockets (small) plus 50
#                               requests in flight is what fits. The app also caps sockets per account and
#                               per address.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-server-header", "--ws-max-size", "8192", "--ws-per-message-deflate", "false", "--limit-concurrency", "150", "--no-proxy-headers"]
