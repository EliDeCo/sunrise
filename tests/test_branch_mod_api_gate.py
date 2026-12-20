"""Unit and end-to-end tests for the branch-level mod-API gate (dev/*, nightly/*, release/*)."""

import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from tools.ci import branch_mod_api_gate as gate
from tools.ci import nightly_set

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("surface_report", ROOT / "tools/ci/surface_report.py")
surface_report = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(surface_report)

REPO = "sunrise-org/sunrise"
PR = "42"
BASE_SHA = "1" * 40
HEAD_SHA = "2" * 40
OTHER_SHA = "3" * 40
OWNER_1 = 11256132
OWNER_2 = 94451745
ATTACKER = 99999991
BASE_COUNCIL = f"{OWNER_1} owner1\n{OWNER_2} owner2\n"
MERGE_COMMIT = f"tree {'a' * 40}\nparent {BASE_SHA}\nparent {HEAD_SHA}\nauthor x\n\nMerge PR\n"
DIFF_BREAKING = {"verdict": "breaking", "changes": [{"id": "fn:removed", "class": "breaking"}]}
DIFF_CONDITIONAL = {"verdict": "conditional", "changes": [{"id": "fn:changed", "class": "conditional"}]}
DIFF_ADDITIVE = {"verdict": "additive", "changes": [{"id": "fn:added", "class": "additive"}]}
DIFF_IDENTICAL = {"verdict": "identical", "changes": []}
DIFF_ADVISORY = {"verdict": "advisory", "changes": [{"id": "internal:x", "class": "advisory"}]}


def review(uid, login, state, commit_id=HEAD_SHA):
    return {"user": {"id": uid, "login": login}, "state": state, "commit_id": commit_id}


def python_stub(path: Path, source: str, **values) -> str:
    path.write_text("".join(f"{name} = {value!r}\n" for name, value in values.items()) + source)
    return str(path)


class ScopedOs:
    def __init__(self, environ: dict[str, str]):
        self.environ = environ

    def __getattr__(self, name):
        return getattr(os, name)


class BranchClassificationTests(unittest.TestCase):
    def test_protected_branches(self):
        refs = (
            "dev/26.3", "nightly/26.3", "release/26.3", "dev/26.4",
            "refs/heads/dev/26.3", "refs/heads/nightly/26.3", "refs/heads/release/26.3",
        )
        for ref in refs:
            with self.subTest(ref=ref):
                self.assertTrue(gate.is_protected_mod_api_branch(ref))

    def test_non_protected_and_malformed_branches(self):
        refs = (
            "main", "refs/heads/main", "", None, "dev", "dev/", "nightly/", "release/",
            "feature/dev/26.3", "refs/tags/release/26.3", "refs/heads/refs/heads/dev/26.3",
            "dev/26.3 ", " dev/26.3", "dev/26.3\n", "dev/26.3\t", "dev/26.3\0",
        )
        for ref in refs:
            with self.subTest(ref=ref):
                self.assertFalse(gate.is_protected_mod_api_branch(ref))


class DiffAndOwnerUnitTests(unittest.TestCase):
    def test_read_diff_verdict_accepts_valid_and_rejects_inconsistent_or_corrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "diff.json"
            self.assertEqual(gate.read_diff_verdict(path)[0], None)
            for raw in ("{bad json", "[]", json.dumps({"verdict": "unknown", "changes": []}),
                        json.dumps({"verdict": "breaking", "changes": "not-a-list"}),
                        json.dumps({"verdict": "additive", "changes": [{"id": "fn:a", "class": "breaking"}]}),
                        json.dumps({"verdict": "identical", "changes": [{"id": "fn:a", "class": "conditional"}]})):
                with self.subTest(raw=raw):
                    path.write_text(raw, encoding="utf-8")
                    verdict, _, err = gate.read_diff_verdict(path)
                    self.assertIsNone(verdict)
                    self.assertTrue(err)
            path.write_text(json.dumps(DIFF_BREAKING), encoding="utf-8")
            self.assertEqual(gate.read_diff_verdict(path), ("breaking", ["fn:removed"], ""))

    def test_owner_ids_for_base_reads_only_base_sha_council(self):
        calls = []

        def git_text(*args):
            calls.append(args)
            if args == ("show", f"{BASE_SHA}:{nightly_set.COUNCIL}"):
                return f"{OWNER_2} owner2\n"
            raise AssertionError(f"unexpected git call: {args}")

        with mock.patch.object(nightly_set, "OWNER_ID", OWNER_1):
            ids, err = gate.owner_ids_for_base(BASE_SHA, git_text)
        self.assertEqual(err, "")
        self.assertEqual(ids, frozenset({OWNER_1, OWNER_2}))
        self.assertNotIn(ATTACKER, ids)
        self.assertEqual(calls, [("show", f"{BASE_SHA}:{nightly_set.COUNCIL}")])

        ids, err = gate.owner_ids_for_base("not-a-sha", git_text)
        self.assertEqual(ids, frozenset())
        self.assertIn("invalid base commit SHA", err)

        def fail_show(*_args):
            raise subprocess.CalledProcessError(128, ["git", "show"])

        ids, err = gate.owner_ids_for_base(BASE_SHA, fail_show)
        self.assertEqual(ids, frozenset())
        self.assertIn("could not read", err)

    def test_verify_owner_approval_rejects_bad_payloads_and_boolean_ids(self):
        owners = frozenset({OWNER_1, OWNER_2})
        for payload in (
            {"not": "a-list"}, ["bad-entry"], [review(True, "owner1", "APPROVED")],
            [{"user": "bad", "state": "APPROVED", "commit_id": HEAD_SHA}],
            [{"user": {"id": OWNER_1, "login": "owner1"}, "state": "UNKNOWN", "commit_id": HEAD_SHA}],
        ):
            with self.subTest(payload=payload):
                ok, _ = gate.verify_owner_approval(
                    REPO, PR, HEAD_SHA, owners, api_get=lambda _path, paginate=False, p=payload: p
                )
                self.assertFalse(ok)

    def test_verify_owner_approval_decision_rules(self):
        owners = frozenset({OWNER_1, OWNER_2})
        for label, reviews, expected_ok, needle in (
            ("non-owner approved", [review(ATTACKER, "attacker", "APPROVED")], False, "no org-owner approval"),
            ("stale owner approval", [review(OWNER_1, "owner1", "APPROVED", OTHER_SHA)], False, "stale approval"),
            ("approved then changes_requested",
             [review(OWNER_1, "owner1", "APPROVED"), review(OWNER_1, "owner1", "CHANGES_REQUESTED")],
             False, "CHANGES_REQUESTED"),
            ("approved then dismissed",
             [review(OWNER_1, "owner1", "APPROVED"), review(OWNER_1, "owner1", "DISMISSED")],
             False, "no org-owner approval"),
            ("owner1 approved owner2 changes_requested",
             [review(OWNER_1, "owner1", "APPROVED"), review(OWNER_2, "owner2", "CHANGES_REQUESTED")],
             False, "CHANGES_REQUESTED"),
            ("owner approved exact head", [review(OWNER_1, "owner1", "APPROVED")], True, "verified"),
            ("owner approved then commented",
             [review(OWNER_1, "owner1", "APPROVED"), review(OWNER_1, "owner1", "COMMENTED")],
             True, "verified"),
        ):
            with self.subTest(label=label):
                ok, detail = gate.verify_owner_approval(
                    REPO, PR, HEAD_SHA, owners, api_get=lambda _path, paginate=False, r=reviews: r
                )
                self.assertIs(ok, expected_ok)
                self.assertIn(needle, detail)


class LoopbackApiServer:
    def __init__(self, handler_fn):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status, headers, body = handler_fn(self.path, outer.url)
                self.send_response(status)
                for key, value in headers:
                    self.send_header(key, value)
                self.end_headers()
                if body is not None:
                    self.wfile.write(body)

            def log_message(self, _fmt, *_args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.timeout = 5
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class LoopbackApiTests(unittest.TestCase):
    def start_server(self, handler_fn) -> LoopbackApiServer:
        srv = LoopbackApiServer(handler_fn)
        self.addCleanup(srv.close)
        return srv

    def test_pagination_collects_page_two_owner_approval(self):
        def handler(path, base_url):
            if path.startswith(f"/repos/{REPO}/pulls/{PR}/reviews?per_page=100") and "page=2" not in path:
                body = json.dumps([review(ATTACKER, "other", "APPROVED")]).encode("utf-8")
                return 200, [("Content-Type", "application/json"),
                             ("Link", f'<{base_url}/repos/{REPO}/pulls/{PR}/reviews?per_page=100&page=2>; rel="next"')], body
            if "page=2" in path:
                body = json.dumps([review(OWNER_1, "owner1", "APPROVED")]).encode("utf-8")
                return 200, [("Content-Type", "application/json")], body
            return 404, [], b"{}"

        srv = self.start_server(handler)
        code, text = gate.enforce_branch_mod_api_gate(
            event="pull_request", base_ref="dev/26.3", pr_number=PR, pr_head_sha=HEAD_SHA,
            merge_head_sha=HEAD_SHA, base_sha=BASE_SHA, repository=REPO, token="tok",
            diff_path=self._write_diff(DIFF_BREAKING), git_text=self._council_git, api_url=srv.url,
        )
        self.assertEqual(code, 0, text)
        self.assertIn("verified", text)

    def test_off_origin_link_redirect_and_max_pages_refused(self):
        def off_origin_link(_path, _base_url):
            return 200, [("Link", '<https://evil.example/reviews?page=2>; rel="next"')], b"[]"

        def cross_origin_redirect(_path, _base_url):
            return 302, [("Location", "https://evil.example/reviews")], b""

        def endless_pages(_path, base_url):
            return 200, [("Link", f'<{base_url}/next>; rel="next"')], b"[]"

        def status_error(code):
            return lambda _path, _base_url: (code, [], b'{"message":"boom"}')

        def bad_json(_path, _base_url):
            return 200, [], b"not-json"

        for label, fn, kwargs, needle in (
            ("off-origin link", off_origin_link, {"paginate": True}, "off-origin pagination URL"),
            ("cross-origin redirect", cross_origin_redirect, {"paginate": False}, "cross-origin redirect"),
            ("max pages exceeded", endless_pages, {"paginate": True, "max_pages": 2}, "exceeded 2 pages"),
            ("http 403", status_error(403), {"paginate": True}, "HTTP 403"),
            ("http 500", status_error(500), {"paginate": True}, "HTTP 500"),
            ("malformed json", bad_json, {"paginate": True}, "malformed JSON"),
        ):
            with self.subTest(label=label):
                srv = self.start_server(fn)
                with self.assertRaisesRegex(gate.ApiError, needle):
                    gate.github_api_get(f"repos/{REPO}/pulls/{PR}/reviews", token="tok",
                                        api_url=srv.url, timeout=5, **kwargs)

    def test_network_error_raises_api_error(self):
        srv = LoopbackApiServer(lambda _p, _u: (200, [], b"[]"))
        url = srv.url
        srv.close()
        with self.assertRaisesRegex(gate.ApiError, "request failed"):
            gate.github_api_get(f"repos/{REPO}/pulls/{PR}/reviews", token="tok", api_url=url, timeout=2)

    def _write_diff(self, payload):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "diff.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    @staticmethod
    def _council_git(*args):
        if args == ("show", f"{BASE_SHA}:{nightly_set.COUNCIL}"):
            return BASE_COUNCIL
        raise AssertionError(f"unexpected git call: {args}")


class SurfaceReportIntegrationTests(unittest.TestCase):
    def start_api(self, reviews, calls_out=None, status=200):
        def handler(path, _base_url):
            if calls_out is not None:
                calls_out.append(path)
            if status != 200:
                return status, [], b'{"message":"fail"}'
            return 200, [("Content-Type", "application/json")], json.dumps(reviews).encode("utf-8")

        srv = LoopbackApiServer(handler)
        self.addCleanup(srv.close)
        return srv.url

    def run_main(self, *, event="pull_request", base_ref="dev/26.3", pr="", pr_number=PR, pr_head_sha=HEAD_SHA,
                 token="secret-gh-token", api_url="", diff_payload=DIFF_BREAKING, report_code=0,
                 write_diff=True, git_fn=None, env_extra=None):
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary.md"
            env = {key: val for key, val in os.environ.items() if key not in ("SUNRISE_STAGE_TOOL", "JOBS")}
            env.update({
                "EVENT": event, "PR": pr, "BASE_REF": base_ref, "PR_NUMBER": pr_number,
                "PR_HEAD_SHA": pr_head_sha, "GITHUB_REPOSITORY": REPO, "GITHUB_API_URL": api_url,
                "GITHUB_STEP_SUMMARY": str(summary), "RUNNER_TEMP": directory,
                "SUNRISE_STAGE_TOOL": "/no/tool", **(env_extra or {}),
            })
            if token is not None:
                env["GH_TOKEN"] = token
            else:
                env.pop("GH_TOKEN", None)

            def default_git(*args):
                if args == ("cat-file", "-p", "HEAD"):
                    return MERGE_COMMIT
                if args == ("show", f"{BASE_SHA}:{nightly_set.COUNCIL}"):
                    return BASE_COUNCIL
                raise AssertionError(f"unexpected git call (must not read head council): {args}")

            def fake_report(_tool, _base, _head, work, _gate_on, **_kwargs):
                if write_diff:
                    (work / "diff.json").write_text(json.dumps(diff_payload), encoding="utf-8")
                return report_code, "Surface: report\n"

            with (mock.patch.object(surface_report, "os", ScopedOs(env)),
                  mock.patch.object(surface_report, "git", side_effect=git_fn or default_git),
                  mock.patch.object(surface_report, "unpack", return_value="tree"),
                  mock.patch.object(surface_report, "report", side_effect=fake_report),
                  mock.patch.object(surface_report, "landed_notes", return_value={}),
                  mock.patch.object(nightly_set, "OWNER_ID", OWNER_1),
                  contextlib.redirect_stdout(io.StringIO()) as out):
                code = surface_report.main([])
            return code, out.getvalue()

    def test_main_pr_breaking_passes_with_zero_api_calls_and_unfetchable_base_passes(self):
        calls = []
        url = self.start_api([], calls_out=calls)
        code, out = self.run_main(base_ref="main", api_url=url, diff_payload=DIFF_BREAKING, report_code=0)
        self.assertEqual(code, 0, out)
        self.assertEqual(calls, [])

        def fail_git(*args):
            raise subprocess.CalledProcessError(128, ["git", *args])

        code, out = self.run_main(base_ref="main", api_url=url, git_fn=fail_git)
        self.assertEqual(code, 0, out)
        self.assertIn("No surface report", out)
        self.assertEqual(calls, [])

    def test_protected_branches_non_breaking_pass_without_token_or_api_calls(self):
        calls = []
        url = self.start_api([], calls_out=calls)
        for branch in ("dev/26.3", "nightly/26.3", "release/26.3"):
            for payload in (DIFF_ADDITIVE, DIFF_IDENTICAL, DIFF_ADVISORY):
                with self.subTest(branch=branch, verdict=payload["verdict"]):
                    code, out = self.run_main(base_ref=branch, token=None, api_url=url, diff_payload=payload)
                    self.assertEqual(code, 0, out)
                    self.assertEqual(calls, [])

    def test_protected_branches_breaking_and_conditional_fail_closed_without_valid_approval(self):
        cases = [
            ("no approval", [], "no org-owner approval"),
            ("non-owner approval", [review(ATTACKER, "attacker", "APPROVED")], "no org-owner approval"),
            ("stale approval", [review(OWNER_1, "owner1", "APPROVED", OTHER_SHA)], "stale approval"),
            ("approved then changes_requested",
             [review(OWNER_1, "owner1", "APPROVED"), review(OWNER_1, "owner1", "CHANGES_REQUESTED")],
             "CHANGES_REQUESTED"),
            ("dismissed approval",
             [review(OWNER_1, "owner1", "APPROVED"), review(OWNER_1, "owner1", "DISMISSED")],
             "no org-owner approval"),
            ("owner conflict",
             [review(OWNER_1, "owner1", "APPROVED"), review(OWNER_2, "owner2", "CHANGES_REQUESTED")],
             "CHANGES_REQUESTED"),
            ("head council attacker", [review(ATTACKER, "attacker", "APPROVED")], "no org-owner approval"),
        ]
        for branch in ("dev/26.3", "nightly/26.3", "release/26.3"):
            for payload in (DIFF_BREAKING, DIFF_CONDITIONAL):
                for label, reviews, needle in cases:
                    with self.subTest(branch=branch, verdict=payload["verdict"], label=label):
                        url = self.start_api(reviews)
                        # Labels have zero effect: even breaking-approved label fails closed.
                        code, out = self.run_main(
                            base_ref=branch, api_url=url, diff_payload=payload, report_code=0,
                            env_extra={"PR_LABELS": json.dumps(["breaking-approved"])},
                        )
                        self.assertEqual(code, 1, out)
                        self.assertIn(needle, out)

    def test_protected_branches_allow_exact_owner_approval_and_still_fail_gate_errors(self):
        for branch in ("dev/26.3", "nightly/26.3", "release/26.3"):
            url = self.start_api([review(OWNER_1, "owner1", "APPROVED"),
                                  review(OWNER_1, "owner1", "COMMENTED")])
            with self.subTest(branch=branch, mode="pull_request"):
                code, out = self.run_main(base_ref=branch, api_url=url, diff_payload=DIFF_BREAKING, report_code=0)
                self.assertEqual(code, 0, out)
                self.assertIn("allowed", out)
            with self.subTest(branch=branch, mode="workflow_dispatch"):
                code, out = self.run_main(event="workflow_dispatch", pr=PR, pr_number=PR, pr_head_sha="",
                                          base_ref=branch, api_url=url, diff_payload=DIFF_BREAKING, report_code=0)
                self.assertEqual(code, 0, out)
                self.assertIn("allowed", out)
            with self.subTest(branch=branch, mode="surface_diff_gate_failed"):
                code, out = self.run_main(base_ref=branch, api_url=url, diff_payload=DIFF_BREAKING, report_code=1)
                self.assertEqual(code, 1, out)

    def test_missing_context_corrupt_diff_token_api_errors_and_unfetchable_base_fail_closed(self):
        url_ok = self.start_api([review(OWNER_1, "owner1", "APPROVED")])
        url_403 = self.start_api([], status=403)

        for label, kwargs, needle in (
            ("missing PR_HEAD_SHA", dict(pr_head_sha="", api_url=url_ok), "missing or invalid PR head SHA"),
            ("mismatched PR_HEAD_SHA", dict(pr_head_sha=OTHER_SHA, api_url=url_ok), "second parent"),
            ("missing GH_TOKEN", dict(token=None, api_url=url_ok), "missing or invalid GH_TOKEN"),
            ("http 403", dict(api_url=url_403), "HTTP 403"),
            ("missing diff.json", dict(write_diff=False, api_url=url_ok), "could not read surface diff JSON"),
            ("inconsistent diff.json",
             dict(diff_payload={"verdict": "additive", "changes": [{"id": "fn:a", "class": "breaking"}]},
                  api_url=url_ok), "inconsistent surface diff"),
        ):
            with self.subTest(label=label):
                code, out = self.run_main(base_ref="dev/26.3", **kwargs)
                self.assertEqual(code, 1, out)
                self.assertIn(needle, out)

        def fail_git(*args):
            raise subprocess.CalledProcessError(128, ["git", *args])

        code, out = self.run_main(base_ref="dev/26.3", api_url=url_ok, git_fn=fail_git)
        self.assertEqual(code, 1, out)
        self.assertIn("No surface report", out)


class TokenIsolationTests(unittest.TestCase):
    def test_tool_env_strips_github_tokens(self):
        fake = {"PATH": os.environ.get("PATH", ""), "GH_TOKEN": "gh-secret", "GITHUB_TOKEN": "gha-secret", "KEEP": "1"}
        with mock.patch.object(surface_report, "os", ScopedOs(fake)):
            env = surface_report._tool_env({"EXTRA": "2"})
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertEqual(env["KEEP"], "1")
        self.assertEqual(env["EXTRA"], "2")

    def test_subprocess_tools_never_receive_github_tokens(self):
        stub_src = r"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
seen = {"GH_TOKEN": os.environ.get("GH_TOKEN"), "GITHUB_TOKEN": os.environ.get("GITHUB_TOKEN")}
with open(LOG, "a", encoding="utf-8") as fh:
    fh.write(json.dumps([args[0], seen]) + "\n")
if args[0] == "surface":
    Path(args[2]).write_text("{}\n")
elif args[0] == "surface-diff":
    Path(args[args.index("--json") + 1]).write_text(json.dumps({"verdict": "additive", "changes": []}))
"""
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            log = work / "env.jsonl"
            tool = [sys.executable, python_stub(work / "stage.py", stub_src, LOG=str(log))]
            base, head = work / "base", work / "head"
            for side in (base, head):
                marker = side / surface_report.SOURCE_LAYOUT
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(surface_report.source_layout(surface_report.ROOT) + "\n")
            fake_env = {**os.environ, "GH_TOKEN": "gh-secret", "GITHUB_TOKEN": "gha-secret"}
            with mock.patch.object(surface_report, "os", ScopedOs(fake_env)):
                code, out = surface_report.report(tool, base, head, work, True, abi=True)
            self.assertEqual(code, 0, out)
            entries = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertTrue({"surface", "surface-diff"}.issubset({cmd for cmd, _ in entries}))
            for cmd, seen in entries:
                with self.subTest(cmd=cmd):
                    self.assertEqual(seen, {"GH_TOKEN": None, "GITHUB_TOKEN": None})

    def test_build_tool_and_tree_tool_strip_github_tokens(self):
        fake_env = {**os.environ, "GH_TOKEN": "gh-secret", "GITHUB_TOKEN": "gha-secret"}
        seen_envs = []
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            exe = work / "sunrise-stage"
            exe.touch()
            artifact = json.dumps({"reason": "compiler-artifact", "target": {"name": "sunrise-stage", "kind": ["bin"]},
                                   "profile": {"test": False}, "executable": str(exe)}) + "\n"

            def fake_run(cmd, **kwargs):
                seen_envs.append((cmd[0], kwargs.get("env")))
                if "--target-dir" in cmd:
                    target = Path(cmd[cmd.index("--target-dir") + 1])
                    suffix = ".exe" if sys.platform == "win32" else ""
                    built = target / "debug" / f"sunrise-stage{suffix}"
                    built.parent.mkdir(parents=True, exist_ok=True)
                    built.write_text("bin")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 0, artifact, "")

            with (mock.patch.object(surface_report, "os", ScopedOs(fake_env)),
                  mock.patch.object(surface_report.subprocess, "run", side_effect=fake_run)):
                surface_report.build_tool([])
                surface_report.tree_tool(work, work, work / "target")
        self.assertEqual(len(seen_envs), 2)
        for _prog, env in seen_envs:
            self.assertIsNotNone(env)
            self.assertNotIn("GH_TOKEN", env)
            self.assertNotIn("GITHUB_TOKEN", env)


if __name__ == "__main__":
    unittest.main()
