#!/usr/bin/env python3
"""Checks rules of this repository that no other tool reads.

Each rule guards a line that could be removed or mistyped with every other check still green: actionlint reads
syntax, hadolint has no digest rule and `docker compose config` accepts any image name. Run it from anywhere:

    python3 .github/scripts/check_repo_rules.py [repository root]

It prints one line per broken rule and exits with 1. It needs PyYAML. The CI job `workflows` runs it on every
change. test_check_repo_rules.py breaks a copy of the repository once per rule and expects each to be caught.
"""
import fnmatch
import glob
import json
import os
import pathlib
import re
import sys

try:
    import yaml
except ImportError:
    sys.exit("PyYAML is needed for this check: pip install PyYAML")

WORKFLOWS = ".github/workflows"
DOCKERFILES = ("backend/Dockerfile", "frontend/Dockerfile")
# the Compose files whose images must be pinned. The development file is left out: it follows the tags on purpose
PINNED_COMPOSE_FILES = ("infra/docker-compose.prod.yml", "infra/monitoring/docker-compose.monitoring.yml")
# name, a tag and a whole sha256 digest
PINNED = re.compile(r"^[A-Za-z0-9._/-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")
# what CodeQL's Go autobuilder runs when it finds one of these in the folder it starts in (CodeQL 2.27,
# go/extractor/autobuilder/autobuilder.go)
BUILD_SCRIPTS = ("Makefile", "makefile", "GNUmakefile", "build.ninja", "build", "build.sh")
REPOSITORY_GUARD = "github.repository == 'phaemos/phaemos'"


def load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def workflow_files(root):
    return sorted((root / WORKFLOWS).glob("*.yml"))


# ------------------------------------------------------------------------------------------------ image digests
def dockerfile_images(path):
    """(line number, image) for every FROM that names an image and not an earlier stage."""
    stages, found = set(), []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        match = re.match(r"\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?\s*$", line, re.IGNORECASE)
        if not match:
            continue
        image, alias = match.group(1), match.group(2)
        if image.lower() not in stages and image.lower() != "scratch":
            found.append((number, image))
        if alias:
            stages.add(alias.lower())
    return found


def workflow_images(node, trail=()):
    """(where, value) for every text under a key named image or ending in _IMAGE, anywhere in a workflow."""
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, str) and isinstance(key, str) and (key == "image" or key.endswith("_IMAGE")):
                yield ".".join(trail + (key,)), value
            else:
                yield from workflow_images(value, trail + (str(key),))
    elif isinstance(node, list):
        for index, item in enumerate(node):
            yield from workflow_images(item, trail + (str(index),))


def check_image_pins(root):
    """A tag can be moved to other content. A digest cannot, so every image we build on or run is named by both."""
    problems = []
    for rel in DOCKERFILES:
        images = dockerfile_images(root / rel)
        if not images:
            problems.append(f"{rel} has no FROM line that names an image")
        for number, image in images:
            if not PINNED.match(image):
                problems.append(f"{rel}:{number} the base image {image} is not pinned as name:tag@sha256:<64 hex>")
    for rel in PINNED_COMPOSE_FILES:
        for name, service in (load(root / rel).get("services") or {}).items():
            # a service with a build section names the image it builds, which has no digest to pin
            if isinstance(service, dict) and "image" in service and "build" not in service:
                if not PINNED.match(str(service["image"])):
                    problems.append(f"{rel} service {name}: the image {service['image']} is not pinned as name:tag@sha256:<64 hex>")
    for path in workflow_files(root):
        for where, image in workflow_images(load(path)):
            if not PINNED.match(image):
                problems.append(f"{WORKFLOWS}/{path.name} {where}: the image {image} is not pinned as name:tag@sha256:<64 hex>")
    return problems


def check_dockerfile_user(root):
    """hadolint says nothing when the USER line is gone, which would run the container as root."""
    problems = []
    for rel in DOCKERFILES:
        user = None
        for line in (root / rel).read_text(encoding="utf-8").splitlines():
            if re.match(r"\s*FROM\s", line, re.IGNORECASE):
                user = None
            match = re.match(r"\s*USER\s+(\S+)", line, re.IGNORECASE)
            if match:
                user = match.group(1)
        if user is None:
            problems.append(f"{rel} sets no USER in its last stage, so the container would run as root")
        elif user.split(":")[0] in ("root", "0"):
            problems.append(f"{rel} ends as USER {user}")
    return problems


# ------------------------------------------------------------------------------------------------------- CodeQL
def check_codeql_build_folder(root):
    """The Go autobuilder runs `make` where it starts. At the repository root that is `make dev`, which never ends."""
    problems = []
    for path in workflow_files(root):
        for job_id, job in (load(path).get("jobs") or {}).items():
            steps = [s for s in job.get("steps") or [] if isinstance(s, dict)]
            actions = [str(s.get("uses", "")) for s in steps]
            if not any(a.startswith("github/codeql-action/") for a in actions):
                continue
            where = f"{WORKFLOWS}/{path.name} job {job_id}"
            matrix = ((job.get("strategy") or {}).get("matrix") or {}).get("include") or []
            modes = [e.get("build-mode") for e in matrix if isinstance(e, dict)]
            modes += [(s.get("with") or {}).get("build-mode") for s in steps if str(s.get("uses", "")).startswith("github/codeql-action/init@")]
            autobuild = [s for s in steps if str(s.get("uses", "")).startswith("github/codeql-action/autobuild@")]
            if "autobuild" in modes and not autobuild:
                problems.append(f"{where} uses build-mode autobuild with no Autobuild step, so the analysis step runs the autobuilder at the repository root")
            for step in autobuild:
                # a step whose condition never holds leaves the build to the analysis step, which starts at the root
                condition = re.sub(r"^\$\{\{|\}\}$", "", str(step.get("if", "")).strip()).strip()
                if condition and re.sub(r"\s+", " ", condition) != "matrix.build-mode == 'autobuild'":
                    problems.append(f"{where}: the Autobuild step runs only if {condition}. It must have no condition or matrix.build-mode == 'autobuild'")
                    continue
                folder = (step.get("with") or {}).get("working-directory")
                if not folder:
                    problems.append(f"{where}: the Autobuild step has no working-directory, so the autobuilder starts at the repository root")
                    continue
                target = root / str(folder)
                if not target.is_dir():
                    problems.append(f"{where}: the Autobuild working-directory {folder} is not a folder")
                    continue
                scripts = sorted(n for n in os.listdir(target) if n in BUILD_SCRIPTS and (target / n).is_file())
                if scripts:
                    problems.append(f"{where}: the Autobuild working-directory {folder} holds {', '.join(scripts)}, which the autobuilder would run")
    return problems


# -------------------------------------------------------------------------------------------------------- audits
WORKER = "discord/worker"
# npm takes the same setting from the command line, from an npm_config_ variable (any case) and from .npmrc
DROPS_DEV_FLAG = re.compile(r"--omit[= ]+dev\b|--production\b|--only[= ]+prod")
DROPS_DEV_SETTING = re.compile(r"^\s*(omit\s*=.*\bdev\b|production\s*=\s*true\b|only\s*=\s*prod)", re.IGNORECASE)


def check_worker_audit(root):
    """The worker has only development packages, so an audit that leaves them out reads nothing and always passes."""
    problems, seen = [], 0
    workflow = load(root / WORKFLOWS / "audit.yml")
    message = f"{WORKFLOWS}/audit.yml: the worker audit leaves out the development packages, which are all it has"
    for job in (workflow.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            run = str(step.get("run", ""))
            if step.get("working-directory") == WORKER and "npm audit" in run:
                seen += 1
                env = {**(workflow.get("env") or {}), **(job.get("env") or {}), **(step.get("env") or {})}
                settings = [f"{str(k)[len('npm_config_'):]}={v}" for k, v in env.items() if str(k).lower().startswith("npm_config_")]
                if DROPS_DEV_FLAG.search(run) or any(DROPS_DEV_SETTING.match(s) for s in settings):
                    problems.append(message)
    if not seen:
        problems.append(f"{WORKFLOWS}/audit.yml has no npm audit step for {WORKER}")
    npmrc = root / WORKER / ".npmrc"
    if npmrc.is_file():
        for number, line in enumerate(npmrc.read_text(encoding="utf-8").splitlines(), 1):
            if DROPS_DEV_SETTING.match(line):
                problems.append(f"{WORKER}/.npmrc:{number} {line.strip()} makes the worker audit leave out the development packages, which are all it has")
    return problems


# ------------------------------------------------------------------------------------------------ the CI gate
def check_ci_gate(root):
    """`CI passed` is the check the main branch requires for this workflow. A job it does not need can fail unseen."""
    jobs = load(root / WORKFLOWS / "ci.yml").get("jobs") or {}

    def needs(job_id):
        value = (jobs.get(job_id) or {}).get("needs") or []
        return {value} if isinstance(value, str) else set(value)

    problems = []
    if "ci-passed" not in jobs:
        return [f"{WORKFLOWS}/ci.yml has no ci-passed job"]
    for job_id in sorted(set(jobs) - {"ci-passed", "ci-alert"} - needs("ci-passed")):
        problems.append(f"{WORKFLOWS}/ci.yml: ci-passed does not need {job_id}, so that job could fail with the required check green")
    if "ci-alert" in jobs:
        for job_id in sorted(set(jobs) - {"ci-alert"} - needs("ci-alert")):
            problems.append(f"{WORKFLOWS}/ci.yml: ci-alert does not need {job_id}, so a failure of that job on main would raise no alert")
    return problems


def check_publish_guard(root):
    """A misspelt guard skips the job for ever behind a green tick. A missing one lets a fork try to publish."""
    problems = []
    for job_id, job in (load(root / WORKFLOWS / "split.yml").get("jobs") or {}).items():
        condition = re.sub(r"^\$\{\{|\}\}$", "", str(job.get("if", "")).strip()).strip()
        clauses = [c.strip(" ()") for c in condition.split("&&")]
        if "||" in condition or REPOSITORY_GUARD not in clauses:
            problems.append(f"{WORKFLOWS}/split.yml job {job_id}: the condition must hold the clause {REPOSITORY_GUARD} (found: {condition or 'none'})")
    return problems


# --------------------------------------------------------------------------------------------- hashed installs
def is_hashed(path):
    return path.is_file() and "--hash=sha256:" in path.read_text(encoding="utf-8", errors="replace")


def unhashed_installs(root, command, folder=None):
    """The hashed requirement files a shell text installs with pip and without --require-hashes."""
    found = []
    for line in re.sub(r"\\\n", " ", command).splitlines():
        if not re.search(r"\bpip3?\b.*\binstall\b", line) or "--require-hashes" in line:
            continue
        for name in re.findall(r"(?:-r|--requirement)[ =]+([^\s;&|]+)", line):
            name = name.strip("\"'")
            places = [root / name] + ([root / folder / name] if folder else [])
            if any(is_hashed(p) for p in places):
                found.append(name)
    return found


def check_hashed_installs(root):
    """pip checks hashes when a file carries them. Only --require-hashes refuses a file that has lost them."""
    problems = []
    for path in workflow_files(root):
        for job_id, job in (load(path).get("jobs") or {}).items():
            default = (((job.get("defaults") or {}).get("run") or {}).get("working-directory"))
            for step in job.get("steps") or []:
                if isinstance(step, dict) and "run" in step:
                    for name in unhashed_installs(root, str(step["run"]), step.get("working-directory") or default):
                        problems.append(f"{WORKFLOWS}/{path.name} job {job_id} installs the hashed file {name} without --require-hashes")
    return problems


def check_docs_deploy_file(root):
    """Nothing else reads vercel.json, so a slip in it would show only as a failed build on the host."""
    problems = []
    settings = json.loads((root / "vercel.json").read_text(encoding="utf-8"))
    install, build = str(settings.get("installCommand", "")), str(settings.get("buildCommand", ""))
    if not re.search(r"\bpip3?\b.*\binstall\b.*-r\s+requirements-docs\.txt", install):
        problems.append("vercel.json: installCommand does not install requirements-docs.txt with pip")
    for name in unhashed_installs(root, install + "\n" + build):
        problems.append(f"vercel.json installs the hashed file {name} without --require-hashes")
    if not re.search(r"\bmkdocs build\b.*--strict\b", build):
        problems.append("vercel.json: buildCommand is not a strict mkdocs build")
    return problems


# ---------------------------------------------------------------------------------------------------- Dependabot
def requirement_files(root, directory):
    """The files Dependabot's pip fetcher reads for a directory, relative to it.

    It takes .txt and .in files with `requirements` in the name from the directory and from every folder one level
    below it (dependabot-core, python/lib/dependabot/python/shared_file_fetcher.rb). A file without that word is
    also read when every line of it is a requirement. That case is not modelled here.
    """
    base = root / directory.strip("/")
    if not base.is_dir():
        return []
    folders = [base] + sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith(".") and p.name != "node_modules")
    return [
        p.relative_to(base).as_posix()
        for folder in folders
        for p in sorted(folder.iterdir())
        if p.is_file() and p.suffix in (".txt", ".in") and "requirements" in p.name
    ]


def is_excluded(name, patterns):
    """exclude-paths as Dependabot applies it (common/lib/dependabot/file_filtering.rb): a path, a folder or a glob."""
    for pattern in patterns or []:
        plain = pattern.strip("/")
        if name == plain or name.startswith(plain + "/"):
            return True
        if pattern.endswith("/**") and name.startswith(pattern[:-3].strip("/") + "/"):
            return True
        if fnmatch.fnmatchcase(name, pattern) or fnmatch.fnmatchcase(name, plain):
            return True
    return False


def check_dependabot_overlap(root):
    """Two pip entries that read one file send two pull requests for it and only one of them has that file's ignores."""
    readers = {}
    for entry in load(root / ".github/dependabot.yml").get("updates") or []:
        if entry.get("package-ecosystem") != "pip":
            continue
        for directory in [entry["directory"]] if "directory" in entry else entry.get("directories") or []:
            for name in requirement_files(root, directory):
                if not is_excluded(name, entry.get("exclude-paths")):
                    readers.setdefault("/".join(filter(None, [directory.strip("/"), name])), []).append(directory)
    return [
        f".github/dependabot.yml: {name} is read by the pip entries for {' and '.join(directories)}. Give the wider one exclude-paths"
        for name, directories in sorted(readers.items())
        if len(directories) > 1
    ]


# ------------------------------------------------------------------------------------------------- policy files
def check_codeowners(root):
    """GitHub accepts a line for a path that does not exist and a line with no owner. Neither does anything."""
    problems = []
    for number, line in enumerate((root / ".github/CODEOWNERS").read_text(encoding="utf-8").splitlines(), 1):
        fields = line.split("#", 1)[0].split()
        if not fields:
            continue
        pattern, owners = fields[0], fields[1:]
        if not owners or not all("@" in owner for owner in owners):
            problems.append(f".github/CODEOWNERS:{number} {pattern} names no owner")
        # a pattern with no leading slash can match at any depth and is not looked up here
        if pattern.startswith("/") and not glob.glob(str(root / pattern.strip("/"))):
            problems.append(f".github/CODEOWNERS:{number} {pattern} matches nothing in the repository")
    return problems


def check_security_links(root):
    """markdownlint does not look at where a link points."""
    problems = []
    for target in re.findall(r"\]\(([^)\s]+)\)", (root / "SECURITY.md").read_text(encoding="utf-8")):
        if re.match(r"[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
            continue
        if not (root / target.split("#", 1)[0]).exists():
            problems.append(f"SECURITY.md links to {target}, which does not exist")
    return problems


RULES = [
    ("image digests", check_image_pins),
    ("container user", check_dockerfile_user),
    ("CodeQL build folder", check_codeql_build_folder),
    ("worker audit", check_worker_audit),
    ("CI gate", check_ci_gate),
    ("publish guard", check_publish_guard),
    ("hashed installs", check_hashed_installs),
    ("docs deploy file", check_docs_deploy_file),
    ("Dependabot overlap", check_dependabot_overlap),
    ("code owners", check_codeowners),
    ("security policy links", check_security_links),
]


def run(root):
    """Every problem as (rule, text). A rule that cannot be read is a problem, never a crash that hides the rest."""
    problems = []
    for title, rule in RULES:
        try:
            found = rule(root)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError) as error:
            found = [f"the rule could not be checked: {type(error).__name__}: {error}"]
        problems.extend((title, text) for text in found)
    return problems


def main(argv):
    root = pathlib.Path(argv[1]).resolve() if len(argv) > 1 else pathlib.Path(__file__).resolve().parents[2]
    problems = run(root)
    for title, text in problems:
        print(f"BROKEN {title}: {text}")
    if problems:
        print(f"{len(problems)} problems found by {len(RULES)} repository rules", file=sys.stderr)
        return 1
    print(f"all {len(RULES)} repository rules hold")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
