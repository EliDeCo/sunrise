"""Contract, real-git council, and CLI tests for .github/workflows/mod-api-gate.yml."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.git_fixture import git_in
from tests.test_branch_mod_api_gate import (
    ATTACKER,
    BASE_COUNCIL,
    DIFF_ADDITIVE,
    DIFF_BREAKING,
    LoopbackApiServer,
    NEW_HASH,
    OLD_HASH,
    OWNER_1,
    PR,
    REPO,
    ScopedOs,
    TRUSTED_STAGE_STUB,
    python_stub,
    review,
)
from tools.ci import branch_mod_api_gate as gate
from tools.ci import vendored_yaml

ROOT = Path(__file__).resolve().parents[1]
yaml = vendored_yaml.load()
_SPEC = importlib.util.spec_from_file_location("surface_report", ROOT / "tools/ci/surface_report.py")
surface_report = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(surface_report)

IDENTITY = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false")


def init_council_repo(root: Path) -> tuple[str, str, object]:
    git = git_in(root)
    git("init", "-q", "-b", "main")
    council = root / ".github/council.txt"
    council.parent.mkdir(parents=True, exist_ok=True)
    council.write_text(BASE_COUNCIL, encoding="utf-8")
    git("add", ".github/council.txt")
    git(*IDENTITY, "commit", "-q", "-m", "base council")
    base_sha = git("rev-parse", "HEAD")
    council.write_text(f"{BASE_COUNCIL}{ATTACKER} attacker\n", encoding="utf-8")
    git("add", ".github/council.txt")
    git(*IDENTITY, "commit", "-q", "-m", "head adds attacker")
    head_sha = git("rev-parse", "HEAD")
    return base_sha, head_sha, git


class RealGitCouncilTests(unittest.TestCase):
    def test_base_council_rejects_attacker_added_on_head(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_sha, head_sha, git = init_council_repo(root)
            ids, err = gate.owner_ids_for_base(base_sha, git)
            self.assertEqual(err, "")
            self.assertNotIn(ATTACKER, ids)
            self.assertIn(OWNER_1, ids)
            diff_path = root / "diff.json"
            diff_path.write_text(json.dumps(DIFF_BREAKING), encoding="utf-8")

            code, text = gate.enforce_branch_mod_api_gate(
                event="pull_request", base_ref="dev/26.3", pr_number=PR, pr_head_sha=head_sha,
                merge_base_sha=base_sha, merge_head_sha=head_sha, base_sha=base_sha,
                repository=REPO, token="tok", diff_path=diff_path, git_text=git,
                api_get=lambda _p, paginate=False: [review(ATTACKER, "attacker", "APPROVED", head_sha)],
            )
            self.assertEqual(code, 1, text)
            self.assertIn("no org-owner approval", text)

            code, text = gate.enforce_branch_mod_api_gate(
                event="pull_request", base_ref="dev/26.3", pr_number=PR, pr_head_sha=head_sha,
                merge_base_sha=base_sha, merge_head_sha=head_sha, base_sha=base_sha,
                repository=REPO, token="tok", diff_path=diff_path, git_text=git,
                api_get=lambda _p, paginate=False: [review(OWNER_1, "owner1", "APPROVED", head_sha)],
            )
            self.assertEqual(code, 0, text)
            self.assertIn("verified", text)


class TrustedBaseDiffCliTests(unittest.TestCase):
    def test_trusted_base_diff_cli_writes_diff_and_github_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_sha, head_sha, _git = init_council_repo(root)
            out_dir = root / "out"
            gh_output = root / "github_output"
            summary = root / "summary.md"
            env = {
                **os.environ,
                "RUNNER_TEMP": str(root),
                "GITHUB_OUTPUT": str(gh_output),
                "GITHUB_STEP_SUMMARY": str(summary),
            }

            def fake_unpack(sha, target):
                Path(target).mkdir(parents=True, exist_ok=True)
                (Path(target) / "sha.txt").write_text(sha, encoding="utf-8")

            def fake_base_tool(_sha, work):
                stub = python_stub(work / "base_stage.py", TRUSTED_STAGE_STUB,
                                   OLD_HASH=OLD_HASH, NEW_HASH=NEW_HASH, DIFF_PAYLOAD=DIFF_BREAKING)
                return [sys.executable, stub]

            with (mock.patch.object(surface_report, "os", ScopedOs(env)),
                  mock.patch.object(surface_report, "ROOT", root),
                  mock.patch.object(surface_report, "unpack", side_effect=fake_unpack),
                  mock.patch.object(surface_report, "base_tool", side_effect=fake_base_tool),
                  contextlib.redirect_stdout(io.StringIO())):
                code = surface_report.main(["--trusted-base-diff", base_sha, head_sha, "--out-dir", str(out_dir)])

            self.assertEqual(code, 0)
            written = out_dir / "trusted-diff.json"
            self.assertTrue(written.is_file())
            parsed = dict(line.split("=", 1) for line in gh_output.read_text(encoding="utf-8").splitlines())
            self.assertEqual(parsed, {
                "verdict": "breaking",
                "base_hash": OLD_HASH,
                "head_hash": NEW_HASH,
                "diff_sha256": hashlib.sha256(written.read_bytes()).hexdigest(),
            })

    def test_trusted_base_diff_cli_rejects_invalid_sha(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as out:
            code = surface_report.main(["--trusted-base-diff", "bad-sha", "2" * 40, "--out-dir", directory])
        self.assertEqual(code, 1)
        self.assertIn("invalid commit SHA", out.getvalue())


@unittest.skipUnless(os.environ.get("SUNRISE_STAGE_TOOL"), "set SUNRISE_STAGE_TOOL to test the real classifier")
class RealStageClassifierSchemaTests(unittest.TestCase):
    def test_real_surface_diff_json_matches_read_diff_verdict_contract(self):
        loop = {"id": "loop:entities.tick", "kind": "loop", "hash": "loop-1", "entry": "ServerGame::tick_entities",
                "generic": "tick_entities_with", "slot": "TickSlot", "side": "server"}
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            base_json, head_json, diff_json = work / "base.json", work / "head.json", work / "diff.json"
            base_json.write_text(json.dumps({"schema": 3, "hash": "base-hash", "engine_items": [loop]}), encoding="utf-8")
            head_json.write_text(json.dumps({"schema": 3, "hash": "head-hash", "engine_items": []}), encoding="utf-8")
            proc = subprocess.run(
                [os.environ["SUNRISE_STAGE_TOOL"], "surface-diff", str(base_json), str(head_json), "--json", str(diff_json)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            verdict, breaking_ids, err = gate.read_diff_verdict(
                diff_json, expected_old_hash="base-hash", expected_new_hash="head-hash"
            )
            self.assertEqual(err, "")
            self.assertEqual(verdict, "breaking")
            self.assertEqual(breaking_ids, ["loop:entities.tick"])


class GateCliTests(unittest.TestCase):
    def start_server(self, handler_fn) -> LoopbackApiServer:
        srv = LoopbackApiServer(handler_fn)
        self.addCleanup(srv.close)
        return srv

    def pr_payload(self, *, state="open", base_ref="dev/26.3", base_sha="1" * 40, head_sha="2" * 40, head_repo=REPO):
        return {
            "state": state,
            "base": {"ref": base_ref, "sha": base_sha, "repo": {"full_name": REPO}},
            "head": {"sha": head_sha, "repo": {"full_name": head_repo}},
        }

    def test_resolve_pr_cli(self):
        base_sha, head_sha = "1" * 40, "2" * 40
        cases = (
            ("protected open", 200, json.dumps(self.pr_payload()).encode(), [], 0, "active=true"),
            ("main open", 200, json.dumps(self.pr_payload(base_ref="main")).encode(), [], 0, "active=false"),
            ("closed pr", 200, json.dumps(self.pr_payload(state="closed")).encode(), [], 1, "not open"),
            ("sha mismatch", 200, json.dumps(self.pr_payload()).encode(),
             ["--expected-head-sha", "3" * 40], 1, "does not match expected"),
            ("malformed json", 200, b"{not-json", [], 1, "malformed JSON"),
        )
        for label, status, body, extra, want_code, needle in cases:
            with self.subTest(label=label):
                srv = self.start_server(lambda _p, _u, s=status, b=body: (s, [("Content-Type", "application/json")], b))
                env = {**os.environ, "GH_TOKEN": "tok"}
                with (mock.patch.object(gate, "os", ScopedOs(env)),
                      contextlib.redirect_stdout(io.StringIO()) as out,
                      contextlib.redirect_stderr(io.StringIO()) as err):
                    code = gate.main(["resolve-pr", "--repository", REPO, "--pr", PR, "--api-url", srv.url, *extra])
                self.assertEqual(code, want_code, out.getvalue() + err.getvalue())
                self.assertIn(needle, out.getvalue() if want_code == 0 else err.getvalue())
        self.assertNotEqual(base_sha, head_sha)

    def test_check_cli_enforces_digest_and_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_sha, head_sha, _git = init_council_repo(root)
            add_path = root / "add.json"
            add_bytes = json.dumps(DIFF_ADDITIVE).encode("utf-8")
            add_path.write_bytes(add_bytes)
            add_sha = hashlib.sha256(add_bytes).hexdigest()

            brk_path = root / "brk.json"
            brk_bytes = json.dumps(DIFF_BREAKING).encode("utf-8")
            brk_path.write_bytes(brk_bytes)
            brk_sha = hashlib.sha256(brk_bytes).hexdigest()

            srv = self.start_server(lambda _p, _u: (
                200, [("Content-Type", "application/json")],
                json.dumps([review(OWNER_1, "owner1", "APPROVED", head_sha)]).encode("utf-8"),
            ))
            env = {**os.environ, "GH_TOKEN": "tok", "GITHUB_STEP_SUMMARY": str(root / "summary.md")}
            with mock.patch.object(gate, "_ROOT", root), mock.patch.object(gate, "os", ScopedOs(env)):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    code = gate.main([
                        "check", "--event", "pull_request", "--base-ref", "dev/26.3", "--pr", PR,
                        "--base-sha", base_sha, "--head-sha", head_sha, "--repository", REPO,
                        "--api-url", srv.url, "--diff-json", str(add_path),
                        "--expected-diff-sha256", add_sha,
                        "--expected-old-hash", OLD_HASH, "--expected-new-hash", NEW_HASH,
                    ])
                self.assertEqual(code, 0, out.getvalue())

                with contextlib.redirect_stdout(io.StringIO()) as out:
                    code = gate.main([
                        "check", "--event", "pull_request", "--base-ref", "dev/26.3", "--pr", PR,
                        "--base-sha", base_sha, "--head-sha", head_sha, "--repository", REPO,
                        "--api-url", srv.url, "--diff-json", str(brk_path),
                        "--expected-diff-sha256", brk_sha,
                        "--expected-old-hash", OLD_HASH, "--expected-new-hash", NEW_HASH,
                    ])
                self.assertEqual(code, 0, out.getvalue())

                tampered = root / "tampered.json"
                tampered.write_bytes(add_bytes + b" ")
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    code = gate.main([
                        "check", "--event", "pull_request", "--base-ref", "dev/26.3", "--pr", PR,
                        "--base-sha", base_sha, "--head-sha", head_sha, "--repository", REPO,
                        "--api-url", srv.url, "--diff-json", str(tampered),
                        "--expected-diff-sha256", add_sha,
                    ])
                self.assertEqual(code, 1, out.getvalue())
                self.assertIn("SHA-256 mismatch", out.getvalue())


class ModApiGateWorkflowContractTests(unittest.TestCase):
    def setUp(self):
        self.doc = yaml.load((ROOT / ".github/workflows/mod-api-gate.yml").read_text(encoding="utf-8"),
                             Loader=yaml.BaseLoader)
        self.jobs = self.doc["jobs"]

    def test_triggers_runners_and_pinned_checkouts(self):
        triggers = self.doc["on"]
        self.assertIn("edited", triggers["pull_request"]["types"])
        self.assertEqual(triggers["pull_request_review"]["types"], ["submitted", "dismissed"])
        self.assertIn("workflow_dispatch", triggers)
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        for name, job in self.jobs.items():
            with self.subTest(job=name):
                self.assertEqual(job["runs-on"], "ubuntu-latest")
                for step in job.get("steps", []):
                    if step.get("uses") == "actions/checkout@v4":
                        self.assertEqual(step["with"]["ref"], "main")
                        self.assertEqual(step["with"]["persist-credentials"], "false")

    def test_surface_job_has_no_extra_permissions_or_token(self):
        surface = self.jobs["mod-api-surface"]
        self.assertNotIn("permissions", surface)
        for step in surface["steps"]:
            self.assertNotIn("GH_TOKEN", step.get("env", {}))
            self.assertNotIn("GH_TOKEN", step.get("run", ""))

    def test_gate_job_reads_reviews_fails_closed_and_runs_no_cargo(self):
        gate_job = self.jobs["mod-api-gate"]
        self.assertEqual(gate_job["permissions"], {"contents": "read", "pull-requests": "read"})
        first = gate_job["steps"][0]
        self.assertIn("needs.mod-api-surface.result != 'success'", first["if"])
        self.assertEqual(first["run"], "exit 1")
        for step in gate_job["steps"]:
            self.assertNotIn("cargo", step.get("run", ""))

    def test_status_job_has_no_checkout_and_posts_bound_context(self):
        status = self.jobs["mod-api-status"]
        self.assertEqual(status["permissions"], {"statuses": "write"})
        self.assertFalse(any(step.get("uses", "").startswith("actions/checkout") for step in status["steps"]))
        step = status["steps"][0]
        for key in ("PR_NUMBER", "BASE_REF", "BASE_SHA", "HEAD_SHA"):
            self.assertIn(key, step["env"])
        self.assertIn('"context": "mod-api-gate"', step["run"])
        self.assertIn("PR #{os.environ['PR_NUMBER']}", step["run"])
        self.assertIn("os.environ['BASE_REF']", step["run"])
        self.assertIn("os.environ['BASE_SHA']", step["run"])
        self.assertIn("os.environ['HEAD_SHA']", step["run"])


if __name__ == "__main__":
    unittest.main()
