"""Tests for check_repo_rules.py and for the checks of docs/overrides/check_site.py that need no browser.

Each rule test copies the files the rules read into a scratch folder, breaks one line the way a later edit could and
expects the rule to name it. A clean copy must pass, so a rule that fires on everything fails too. Standard library
and PyYAML only. Run from the repository root:

    python -m unittest discover -s .github/scripts -p "test_*.py"
"""
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

import check_repo_rules  # noqa: E402


def load_check_site():
    spec = importlib.util.spec_from_file_location("check_site", ROOT / "docs" / "overrides" / "check_site.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_site = load_check_site()


def tracked_files():
    """The tracked files of the repository. Every file under the root when git cannot say."""
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True).stdout
        return [p for p in out.decode().split("\0") if p]
    except (OSError, subprocess.CalledProcessError):
        return [p.relative_to(ROOT).as_posix() for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts]


def wanted(path):
    """The files the rules read: the workflows and settings, the images, the requirement files and the link targets."""
    name = path.rsplit("/", 1)[-1]
    return (
        path.startswith((".github/", "infra/scripts/", "client/go/"))
        or path in check_repo_rules.DOCKERFILES
        or path in check_repo_rules.PINNED_COMPOSE_FILES
        or path in ("vercel.json", "SECURITY.md", "Makefile", "discord/worker/.npmrc")
        or "requirements" in name
    )


class RepositoryRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = pathlib.Path(tempfile.mkdtemp(prefix="repo-rules-"))
        cls.base = cls.scratch / "base"
        files = [p for p in tracked_files() if wanted(p)]
        security = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
        files += [t.split("#")[0] for t in re.findall(r"\]\(([^)\s:#]+[^)\s]*)\)", security)]
        for rel in sorted(set(files)):
            source = ROOT / rel
            if source.is_file():
                (cls.base / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, cls.base / rel)
        cls.count = 0

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.scratch, ignore_errors=True)

    def copy(self):
        type(self).count += 1
        target = self.scratch / f"case-{self.count}"
        shutil.copytree(self.base, target)
        return target

    def edit(self, root, rel, old, new, count=1):
        path = root / rel
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count(old), count, f"the test expects {old!r} {count} times in {rel}")
        path.write_text(text.replace(old, new), encoding="utf-8")

    def assertCaught(self, root, rule, words):
        problems = check_repo_rules.run(root)
        hits = [text for title, text in problems if title == rule]
        self.assertTrue(hits, f"rule {rule!r} did not fire. All problems: {problems}")
        self.assertTrue(any(words in text for text in hits), f"{words!r} not in {hits}")
        self.assertEqual({title for title, _ in problems}, {rule}, "only the broken rule may fire")

    # -------------------------------------------------------------------------------------------- the clean case
    def test_the_repository_passes(self):
        self.assertEqual(check_repo_rules.run(ROOT), [])

    def test_a_clean_copy_passes(self):
        self.assertEqual(check_repo_rules.run(self.copy()), [])

    def test_main_exit_codes(self):
        self.assertEqual(check_repo_rules.main(["x", str(self.copy())]), 0)
        root = self.copy()
        (root / "SECURITY.md").write_text("[gone](nowhere.md)\n", encoding="utf-8")
        self.assertEqual(check_repo_rules.main(["x", str(root)]), 1)

    # ------------------------------------------------------------------------------------------------ image digests
    def test_dashboard_base_without_digest(self):
        root = self.copy()
        text = (root / "frontend/Dockerfile").read_text(encoding="utf-8")
        (root / "frontend/Dockerfile").write_text(re.sub(r"(FROM node:24-alpine)@sha256:[0-9a-f]{64}", r"\1", text), encoding="utf-8")
        self.assertCaught(root, "image digests", "frontend/Dockerfile")

    def test_backend_base_without_digest(self):
        root = self.copy()
        text = (root / "backend/Dockerfile").read_text(encoding="utf-8")
        (root / "backend/Dockerfile").write_text(re.sub(r"@sha256:[0-9a-f]{64}", "", text, count=1), encoding="utf-8")
        self.assertCaught(root, "image digests", "backend/Dockerfile")

    def test_monitoring_digest_cut_short(self):
        root = self.copy()
        rel = "infra/monitoring/docker-compose.monitoring.yml"
        text = (root / rel).read_text(encoding="utf-8")
        (root / rel).write_text(re.sub(r"(prom/prometheus:\S+@sha256:)([0-9a-f]{64})", lambda m: m.group(1) + m.group(2)[:10], text), encoding="utf-8")
        self.assertCaught(root, "image digests", "service prometheus")

    def test_prod_database_without_digest(self):
        root = self.copy()
        rel = "infra/docker-compose.prod.yml"
        text = (root / rel).read_text(encoding="utf-8")
        (root / rel).write_text(re.sub(r"(image: postgres:[^@\s]+)@sha256:[0-9a-f]{64}", r"\1", text), encoding="utf-8")
        self.assertCaught(root, "image digests", "infra/docker-compose.prod.yml")

    def test_workflow_image_without_digest(self):
        root = self.copy()
        rel = ".github/workflows/ci.yml"
        text = (root / rel).read_text(encoding="utf-8")
        (root / rel).write_text(re.sub(r"(HADOLINT_IMAGE: \S+?)@sha256:[0-9a-f]{64}", r"\1", text), encoding="utf-8")
        self.assertCaught(root, "image digests", "HADOLINT_IMAGE")

    # ----------------------------------------------------------------------------------------------- container user
    def test_dashboard_without_user(self):
        root = self.copy()
        self.edit(root, "frontend/Dockerfile", "\nUSER node\n", "\n")
        self.assertCaught(root, "container user", "frontend/Dockerfile")

    def test_backend_ends_as_root(self):
        root = self.copy()
        self.edit(root, "backend/Dockerfile", "\nUSER phaemos\n", "\nUSER root\n")
        self.assertCaught(root, "container user", "USER root")

    # -------------------------------------------------------------------------------------------------------- CodeQL
    def test_go_autobuild_at_the_root(self):
        root = self.copy()
        self.edit(root, ".github/workflows/codeql.yml", "        with:\n          working-directory: client/go\n", "")
        self.assertCaught(root, "CodeQL build folder", "no working-directory")

    def test_go_autobuild_in_a_folder_with_a_makefile(self):
        root = self.copy()
        self.edit(root, ".github/workflows/codeql.yml", "working-directory: client/go", "working-directory: .")
        self.assertCaught(root, "CodeQL build folder", "Makefile")

    def test_go_autobuild_step_removed(self):
        root = self.copy()
        path = root / ".github/workflows/codeql.yml"
        text = path.read_text(encoding="utf-8")
        start = text.index("      - name: Autobuild\n")
        end = text.index("      - name: Perform CodeQL analysis")
        path.write_text(text[:start] + text[end:], encoding="utf-8")
        self.assertCaught(root, "CodeQL build folder", "no Autobuild step")

    def test_go_autobuild_condition_never_holds(self):
        # the step is skipped, so the analysis step runs the autobuilder at the root with no folder given
        root = self.copy()
        self.edit(root, ".github/workflows/codeql.yml", "if: matrix.build-mode == 'autobuild'", "if: matrix.build-mode == 'manual'")
        self.assertCaught(root, "CodeQL build folder", "runs only if matrix.build-mode == 'manual'")

    def test_go_autobuild_condition_in_an_expression_passes(self):
        root = self.copy()
        self.edit(root, ".github/workflows/codeql.yml", "if: matrix.build-mode == 'autobuild'", "if: ${{ matrix.build-mode == 'autobuild' }}")
        self.assertEqual(check_repo_rules.run(root), [])

    # ------------------------------------------------------------------------------------------------------- audits
    def test_worker_audit_back_to_production_only(self):
        root = self.copy()
        path = root / ".github/workflows/audit.yml"
        text = path.read_text(encoding="utf-8")
        start = text.index("      - name: Audit the Discord worker")
        run = text.index("npm audit", start)
        path.write_text(text[:run] + "npm audit --omit=dev" + text[run + len("npm audit"):], encoding="utf-8")
        self.assertCaught(root, "worker audit", "development packages")

    def test_worker_npmrc_leaves_out_dev(self):
        root = self.copy()
        with open(root / "discord/worker/.npmrc", "a", encoding="utf-8") as f:
            f.write("omit=dev\n")
        self.assertCaught(root, "worker audit", "discord/worker/.npmrc:")

    def test_worker_audit_step_env_leaves_out_dev(self):
        root = self.copy()
        self.edit(root, ".github/workflows/audit.yml", "        working-directory: discord/worker\n",
                  "        working-directory: discord/worker\n        env:\n          NPM_CONFIG_OMIT: dev\n")
        self.assertCaught(root, "worker audit", "development packages")

    # ------------------------------------------------------------------------------------------------------ CI gate
    def test_ci_passed_misses_a_job(self):
        root = self.copy()
        self.edit(root, ".github/workflows/ci.yml", "      - infra\n      - deploy-config\n      - monitoring\n      - audit\n\n",
                  "      - infra\n      - monitoring\n      - audit\n\n")
        self.assertCaught(root, "CI gate", "ci-passed does not need deploy-config")

    def test_ci_alert_misses_a_job(self):
        root = self.copy()
        self.edit(root, ".github/workflows/ci.yml", "      - monitoring\n      - audit\n      - ci-passed\n", "      - audit\n      - ci-passed\n")
        self.assertCaught(root, "CI gate", "ci-alert does not need monitoring")

    # -------------------------------------------------------------------------------------------------- publish guard
    def test_split_guard_misspelt(self):
        root = self.copy()
        self.edit(root, ".github/workflows/split.yml", "github.repository == 'phaemos/phaemos'", "github.repository == 'phaemos/phaemo'")
        self.assertCaught(root, "publish guard", "phaemos/phaemo")

    def test_split_guard_removed(self):
        root = self.copy()
        path = root / ".github/workflows/split.yml"
        text = path.read_text(encoding="utf-8")
        path.write_text(re.sub(r"\n\s*if: .*github\.repository == 'phaemos/phaemos'.*", "", text), encoding="utf-8")
        self.assertCaught(root, "publish guard", "found: none")

    def test_split_guard_weakened_with_or(self):
        # the guard is still a whole clause when split on &&, so only the || test catches this
        root = self.copy()
        self.edit(root, ".github/workflows/split.yml", "github.repository == 'phaemos/phaemos'",
                  "github.repository == 'phaemos/phaemos' && github.event_name == 'push' || true")
        self.assertCaught(root, "publish guard", "|| true")

    # ------------------------------------------------------------------------------------------------ hashed installs
    def test_docs_install_without_require_hashes(self):
        root = self.copy()
        self.edit(root, ".github/workflows/ci.yml", "install --require-hashes -r requirements-docs.txt", "install -r requirements-docs.txt")
        self.assertCaught(root, "hashed installs", "requirements-docs.txt")

    def test_unhashed_file_is_not_flagged(self):
        # backend/requirements-dev.txt carries no hashes, so installing it without the flag is allowed
        self.assertEqual(check_repo_rules.unhashed_installs(ROOT, "pip install -r backend/requirements-dev.txt"), [])

    def test_continued_line_is_read_as_one(self):
        command = 'pip install \\\n  -r requirements-docs.txt'
        self.assertEqual(check_repo_rules.unhashed_installs(ROOT, command), ["requirements-docs.txt"])

    # ----------------------------------------------------------------------------------------------- docs deploy file
    def test_vercel_build_not_strict(self):
        root = self.copy()
        self.edit(root, "vercel.json", "mkdocs build --strict", "mkdocs build")
        self.assertCaught(root, "docs deploy file", "strict")

    def test_vercel_install_without_hashes(self):
        root = self.copy()
        self.edit(root, "vercel.json", "install --require-hashes -r", "install -r")
        self.assertCaught(root, "docs deploy file", "without --require-hashes")

    def test_vercel_file_unreadable(self):
        root = self.copy()
        (root / "vercel.json").write_text("{ not json", encoding="utf-8")
        self.assertCaught(root, "docs deploy file", "could not be checked")

    # ------------------------------------------------------------------------------------------- Dependabot overlap
    def test_root_pip_entry_reads_the_backend_again(self):
        root = self.copy()
        self.edit(root, ".github/dependabot.yml", '    exclude-paths:\n      - "backend/**"\n      - "discord/**"\n', "")
        self.assertCaught(root, "Dependabot overlap", "backend/requirements.txt")

    def test_exclusion_patterns(self):
        self.assertTrue(check_repo_rules.is_excluded("backend/requirements.txt", ["backend/**"]))
        self.assertTrue(check_repo_rules.is_excluded("backend/requirements.txt", ["/backend"]))
        self.assertTrue(check_repo_rules.is_excluded("backend/requirements.txt", ["backend/*.txt"]))
        self.assertFalse(check_repo_rules.is_excluded("requirements-docs.txt", ["backend/**"]))

    # ------------------------------------------------------------------------------------------------- policy files
    def test_codeowners_path_that_does_not_exist(self):
        root = self.copy()
        with open(root / ".github/CODEOWNERS", "a", encoding="utf-8") as f:
            f.write("/.github/gitleaksignore @zaccesss @phaemos/maintainers\n")
        self.assertCaught(root, "code owners", "/.github/gitleaksignore matches nothing")

    def test_codeowners_line_without_owner(self):
        root = self.copy()
        with open(root / ".github/CODEOWNERS", "a", encoding="utf-8") as f:
            f.write("/SECURITY.md\n")
        self.assertCaught(root, "code owners", "names no owner")

    def test_security_link_to_a_missing_file(self):
        root = self.copy()
        self.edit(root, "SECURITY.md", "(docs/releases.md)", "(docs/release.md)")
        self.assertCaught(root, "security policy links", "docs/release.md")


def write_site(root, index=None, pages=None):
    """A built site with a search index (None leaves it out) and pages given as {relative path: html}."""
    if index is not None:
        (root / "search").mkdir(parents=True, exist_ok=True)
        (root / "search" / "search_index.json").write_text(index if isinstance(index, str) else json.dumps(index), encoding="utf-8")
    # every page GOOD_INDEX points to is built, since the check refuses results for missing pages
    for rel, body in (pages or {"index.html": "<p>Home</p>", "api/index.html": "<p>API</p>"}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body, encoding="utf-8")
    return root


GOOD_INDEX = {
    "config": {"separator": r"[\s\-]+"},
    "docs": [
        {"location": "", "title": "Home", "text": "Every node sends telemetry to the API."},
        {"location": "api/", "title": "API", "text": "The batch route."},
    ],
}


class SiteChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="site-check-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def index_failures(self, index):
        return check_site.check_search_index(str(write_site(self.tmp, index)))[1]

    def test_a_good_index_passes(self):
        self.assertEqual(self.index_failures(GOOD_INDEX), [])

    def test_missing_index(self):
        self.assertIn("missing or unreadable", self.index_failures(None)[0])

    def test_empty_index(self):
        self.assertEqual(self.index_failures({"docs": []}), ["the search index has no entries"])

    def test_index_of_the_wrong_shape_fails_without_a_crash(self):
        shapes = [[], None, {"docs": "text"}, {"docs": [None]}, {"docs": ["entry"]}, "[1, 2]", "null"]
        for shape in shapes:
            with self.subTest(shape=shape):
                failures = check_site.check_search_index(str(write_site(self.tmp / str(len(str(shape))) / "s", shape)))[1]
                self.assertTrue(failures, f"{shape!r} passed")

    def test_null_title_and_text_are_read_as_empty(self):
        index = {"docs": [{"location": "", "title": None, "text": "telemetry"}, {"location": "", "title": "x", "text": None}]}
        self.assertEqual(self.index_failures(index), [])

    def test_word_inside_a_longer_token_is_not_found(self):
        index = {"docs": [{"location": "", "title": "Routes", "text": "/api/v1/telemetry_batch_v2"}]}
        self.assertEqual(self.index_failures(index), ["the search index does not find 'telemetry'"])

    def test_bad_separator_falls_back_to_the_default(self):
        index = {"config": {"separator": "[unclosed"}, "docs": GOOD_INDEX["docs"]}
        self.assertEqual(self.index_failures(index), [])

    def test_folded_step_is_found(self):
        site = write_site(self.tmp, GOOD_INDEX, {"guide/index.html": "<ol><li><p>Open it.\n4. Press save.</p></li></ol>"})
        failures = check_site.check_list_steps(str(site), known={})[1]
        self.assertEqual(len(failures), 1)
        self.assertIn("guide/index.html has 1 list steps folded", failures[0])

    def test_separate_steps_pass(self):
        site = write_site(self.tmp, GOOD_INDEX, {"guide/index.html": "<ol><li><p>Open it.</p></li><li><p>Press save.</p></li></ol>"})
        self.assertEqual(check_site.check_list_steps(str(site), known={})[1], [])

    def test_known_folded_steps_are_allowed_up_to_their_count(self):
        body = "<p>Text.\n2. One.\n3. Two.</p>"
        site = write_site(self.tmp, GOOD_INDEX, {"guide/index.html": body})
        self.assertEqual(check_site.check_list_steps(str(site), known={"guide/index.html": 2})[1], [])
        self.assertEqual(len(check_site.check_list_steps(str(site), known={"guide/index.html": 1})[1]), 1)

    def test_a_number_at_the_start_of_a_paragraph_is_not_a_fold(self):
        site = write_site(self.tmp, GOOD_INDEX, {"index.html": "<p>2026. A year.</p>"})
        self.assertEqual(check_site.check_list_steps(str(site), known={})[1], [])

    def test_no_pages(self):
        (self.tmp / "empty").mkdir()
        self.assertIn("no built page", check_site.check_list_steps(str(self.tmp / "empty"), known={})[1][0])

    def test_no_browser_run_writes_the_report_and_exits_by_the_result(self):
        site = write_site(self.tmp / "site", GOOD_INDEX)
        for index, code in ((GOOD_INDEX, 0), ({"docs": []}, 1)):
            with self.subTest(code=code):
                write_site(site, index)
                out = self.tmp / f"out-{code}"
                run = subprocess.run(
                    [sys.executable, str(ROOT / "docs/overrides/check_site.py"), "--no-browser", "--site", str(site), "--out", str(out)],
                    capture_output=True, text=True,
                )
                self.assertEqual(run.returncode, code, run.stdout + run.stderr)
                self.assertTrue((out / "check-report.md").is_file())
                self.assertIn("--no-browser", (out / "check-report.md").read_text(encoding="utf-8"))

    def test_no_browser_run_fails_on_a_folded_step(self):
        # the CI docs job runs only this mode, so it must run the list-step check and not only the index check
        site = write_site(self.tmp / "site", GOOD_INDEX, {"guide/index.html": "<ol><li><p>Open it.\n4. Press save.</p></li></ol>"})
        out = self.tmp / "out"
        run = subprocess.run(
            [sys.executable, str(ROOT / "docs/overrides/check_site.py"), "--no-browser", "--site", str(site), "--out", str(out)],
            capture_output=True, text=True,
        )
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("guide/index.html has 1 list steps folded", (out / "check-report.md").read_text(encoding="utf-8"))

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "Playwright is not installed")
    def test_browser_that_cannot_start_still_writes_the_report(self):
        site = write_site(self.tmp / "site", GOOD_INDEX)
        out = self.tmp / "out"
        missing = self.tmp / "no-such-chromium"
        run = subprocess.run(
            [sys.executable, str(ROOT / "docs/overrides/check_site.py"), "--no-shots", "--site", str(site), "--out", str(out)],
            capture_output=True, text=True, timeout=120, env={**os.environ, "CHROMIUM_PATH": str(missing)},
        )
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        report = (out / "check-report.md").read_text(encoding="utf-8")
        self.assertIn("Chromium could not start", report)
        self.assertIn("FAIL", report)


if __name__ == "__main__":
    unittest.main()
