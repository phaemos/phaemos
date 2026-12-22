#!/usr/bin/env bash
# checks that the two pinned monitoring images still start with this folder's files. Run it before
# a new version or digest of either image is taken, a Dependabot pull request included:
#
#   bash infra/monitoring/check-start.sh
#
# what it does:
#   - promtool from the pinned Prometheus image reads the scrape file
#   - a throwaway Prometheus starts with the command the Compose file gives it and must become
#     ready with that file loaded
#   - a throwaway Grafana starts with the settings and the provisioning folder the Compose file
#     gives it. It must become healthy, have a Prometheus data source as its default, list every
#     provisioned dashboard, log no provisioning error and send a content security policy header
# the images, the command, the settings and the mounted paths are read from the rendered Compose
# files, so the check follows what the stack would run. The running stack is not touched: the
# throwaway containers have their own names, free loopback ports and their data in memory. They
# are removed on exit. Each image runs as its own user and not as root, so the in-memory data
# folders are open to any user (a root-owned one stops Prometheus at start with permission denied).
#
# the CI job `monitoring` (.github/workflows/ci.yml) runs this script whenever infra/ changes, so a
# new image is started there before it can merge. Run it by hand too before taking one locally.
# needs docker with the compose plugin, curl, openssl and python3. WAIT_SECONDS (default 300) is
# how long each server may take to answer.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${HERE}/../.." && pwd)"
WAIT_SECONDS="${WAIT_SECONDS:-300}"

for tool in docker curl openssl python3; do
    if ! command -v "${tool}" > /dev/null; then
        echo "${tool} is needed and was not found" >&2
        exit 2
    fi
done

work="$(mktemp -d)"
prometheus_name="phaemos-monitoring-check-prometheus-$$"
grafana_name="phaemos-monitoring-check-grafana-$$"
cleanup() {
    docker rm -f "${prometheus_name}" "${grafana_name}" > /dev/null 2>&1 || true
    rm -rf "${work}"
}
trap cleanup EXIT

# a password for this run only. It stays in the temporary folder and goes with it
password="$(openssl rand -hex 16)"

GRAFANA_ADMIN_PASSWORD="${password}" docker compose \
    -f "${REPO_DIR}/infra/docker-compose.yml" \
    -f "${HERE}/docker-compose.monitoring.yml" \
    config --format json > "${work}/config.json"

# the two images, the Prometheus command, Grafana's settings and the mounted paths, as Compose
# resolved them
python3 - "${work}" << 'PY'
import json
import pathlib
import sys

work = pathlib.Path(sys.argv[1])
services = json.loads((work / "config.json").read_text())["services"]


def mount(service, target):
    hits = [v["source"] for v in service.get("volumes", []) if v.get("target") == target]
    if len(hits) != 1:
        sys.exit(f"expected one mount at {target} and found {len(hits)}")
    return hits[0]


prometheus, grafana = services["prometheus"], services["grafana"]
(work / "prometheus.image").write_text(prometheus["image"])
(work / "prometheus.config").write_text(mount(prometheus, "/etc/prometheus/prometheus.yml"))
(work / "prometheus.command").write_text("".join(f"{arg}\n" for arg in prometheus.get("command") or []))
(work / "grafana.image").write_text(grafana["image"])
(work / "grafana.provisioning").write_text(mount(grafana, "/etc/grafana/provisioning"))
settings = {k: v for k, v in (grafana.get("environment") or {}).items() if v is not None}
(work / "grafana.env").write_text("".join(f"{k}={v}\n" for k, v in settings.items()))
PY

prometheus_image="$(cat "${work}/prometheus.image")"
prometheus_config="$(cat "${work}/prometheus.config")"
grafana_image="$(cat "${work}/grafana.image")"
provisioning="$(cat "${work}/grafana.provisioning")"
prometheus_command=()
while IFS= read -r arg; do
    prometheus_command+=("${arg}")
done < "${work}/prometheus.command"

# prints the container's last log lines and stops
fail_with_log() {
    echo "$2 Its last log lines:" >&2
    docker logs "$1" 2>&1 | tail -n 25 >&2 || true
    exit 1
}

# waits until the address answers with a success status
wait_for() {
    local container="$1" address="$2" what="$3" deadline
    deadline=$(( $(date +%s) + WAIT_SECONDS ))
    until curl -fsS -m 5 "${address}" > "${work}/answer" 2> /dev/null; do
        if [ -z "$(docker ps -q --filter "name=^${container}$")" ]; then
            fail_with_log "${container}" "${what} stopped while starting."
        fi
        if [ "$(date +%s)" -ge "${deadline}" ]; then
            fail_with_log "${container}" "${what} did not answer within ${WAIT_SECONDS} seconds."
        fi
        sleep 2
    done
}

published_port() {
    docker port "$1" "$2" | head -n 1 | sed 's/.*://'
}

echo "== promtool reads the scrape file (${prometheus_image})"
docker run --rm --network none --entrypoint promtool \
    -v "${prometheus_config}:/etc/prometheus/prometheus.yml:ro" \
    "${prometheus_image}" check config /etc/prometheus/prometheus.yml

echo "== Prometheus starts with the Compose command"
docker run -d --name "${prometheus_name}" -p 127.0.0.1::9090 \
    --tmpfs /prometheus:rw,mode=1777 \
    -v "${prometheus_config}:/etc/prometheus/prometheus.yml:ro" \
    "${prometheus_image}" ${prometheus_command[@]+"${prometheus_command[@]}"} > /dev/null
prometheus="http://127.0.0.1:$(published_port "${prometheus_name}" 9090/tcp)"
wait_for "${prometheus_name}" "${prometheus}/-/ready" "Prometheus"
curl -fsS -m 10 "${prometheus}/api/v1/status/buildinfo" > "${work}/buildinfo.json"
curl -fsS -m 10 "${prometheus}/api/v1/status/config" > "${work}/loaded.json"
python3 - "${work}" "${prometheus_config}" << 'PY'
import json
import pathlib
import re
import sys

work = pathlib.Path(sys.argv[1])
version = json.loads((work / "buildinfo.json").read_text())["data"]["version"]
loaded = json.loads((work / "loaded.json").read_text())["data"]["yaml"]
jobs = re.findall(r"^\s*-\s*job_name:\s*[\"']?([^\"'\s#]+)", pathlib.Path(sys.argv[2]).read_text(), re.MULTILINE)
missing = [job for job in jobs if f"job_name: {job}" not in loaded]
print(f"Prometheus {version} is ready with {len(jobs) - len(missing)} of {len(jobs)} scrape jobs loaded")
if not jobs or missing:
    sys.exit(f"FAIL scrape jobs missing from the running configuration: {missing or 'the file names none'}")
PY

echo "== Grafana starts with the provisioning (${grafana_image})"
docker run -d --name "${grafana_name}" -p 127.0.0.1::3000 \
    --tmpfs /var/lib/grafana:rw,mode=1777 \
    --env-file "${work}/grafana.env" \
    -v "${provisioning}:/etc/grafana/provisioning:ro" \
    "${grafana_image}" > /dev/null
grafana="http://127.0.0.1:$(published_port "${grafana_name}" 3000/tcp)"
wait_for "${grafana_name}" "${grafana}/api/health" "Grafana"
cp "${work}/answer" "${work}/health.json"

printf 'user = "admin:%s"\n' "${password}" > "${work}/curl.conf"

# the dashboards are loaded a moment after the server answers, so the lists are read until they
# hold everything or half a minute has gone
verdict=1
for _ in $(seq 1 15); do
    curl -fsS -m 10 -K "${work}/curl.conf" "${grafana}/api/datasources" > "${work}/datasources.json" 2> /dev/null || true
    curl -fsS -m 10 -K "${work}/curl.conf" "${grafana}/api/search?type=dash-db" > "${work}/dashboards.json" 2> /dev/null || true
    if python3 - "${work}" "${provisioning}" > "${work}/verdict.txt" 2>&1 << 'PY'
import json
import pathlib
import sys

work, provisioning = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
problems = []


def read(name, empty):
    try:
        return json.loads((work / name).read_text())
    except ValueError:
        problems.append(f"Grafana gave no readable answer for {name}")
        return empty


health = read("health.json", {})
sources = read("datasources.json", [])
listed = {d.get("uid") for d in read("dashboards.json", [])}
if health.get("database") != "ok":
    problems.append(f"the health answer says the database is {health.get('database')!r}")
# the dashboard's panels name no data source, so they use the default one
default = [s.get("type") for s in sources if s.get("isDefault")]
if default != ["prometheus"]:
    problems.append(f"the default data source is not one Prometheus source: {[(s.get('name'), s.get('type')) for s in sources]}")
wanted = {json.loads(p.read_text()).get("uid"): p.name for p in sorted((provisioning / "dashboards").glob("*.json"))}
if not wanted:
    problems.append("no dashboard file was found in the provisioning folder")
for uid, filename in wanted.items():
    if uid not in listed:
        problems.append(f"the dashboard {filename} (uid {uid}) is not listed")
print(f"Grafana {health.get('version')} is healthy: data sources {len(sources)}, dashboards {len(wanted) - sum(u not in listed for u in wanted)} of {len(wanted)}")
for line in problems:
    print(f"FAIL {line}")
sys.exit(1 if problems else 0)
PY
    then
        verdict=0
        break
    fi
    sleep 2
done
cat "${work}/verdict.txt"
if [ "${verdict}" -ne 0 ]; then
    fail_with_log "${grafana_name}" "Grafana started without everything the provisioning folder holds."
fi

# Grafana logs an error for each provisioning folder that is absent (plugins and alerting here) and
# carries on without it. Those lines are left out. Any other provisioning error fails the check
docker logs "${grafana_name}" > "${work}/grafana.log" 2>&1 || true
if grep -E 'level=(error|crit)' "${work}/grafana.log" | grep -i 'provision' \
    | grep -v -E 'error="open /etc/grafana/provisioning/[a-z]+: no such file or directory"' > "${work}/errors.txt"; then
    cat "${work}/errors.txt" >&2
    echo "FAIL Grafana logged the provisioning errors above" >&2
    exit 1
fi

# the Compose file turns the content security policy on, which is what stops a crafted link from
# loading script from another site into a signed-in browser. A start without the header fails
curl -sS -m 10 -o /dev/null -D "${work}/headers.txt" "${grafana}/login"
if ! grep -qi '^content-security-policy:' "${work}/headers.txt"; then
    echo "FAIL Grafana sent no Content-Security-Policy header on /login. Is GF_SECURITY_CONTENT_SECURITY_POLICY still \"true\" in the Compose file?" >&2
    exit 1
fi
echo "the sign-in page carries a content security policy"

echo "monitoring check passed: both pinned images start with this folder's files"
