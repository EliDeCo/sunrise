"""Contract, real-git council/merge, and CLI tests for mod-api-gate workflows."""

import contextlib
import hashlib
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
import zipfile

from tests.git_fixture import git_in
from tests.test_branch_mod_api_gate import (
    ATTACKER, BASE_COUNCIL, DIFF_ADDITIVE, DIFF_BREAKING, NEW_HASH, OLD_HASH, OWNER_1, OWNER_2, PR, REPO,
    ScopedOs, python_stub, review,
)
from tools.ci import branch_mod_api_gate as gate
from tools.ci import mod_api_gate_cli as cli
from tools.ci import vendored_yaml

ROOT = Path(__file__).resolve().parents[1]
yaml = vendored_yaml.load()
_SPEC = importlib.util.spec_from_file_location("surface_report", ROOT / "tools/ci/surface_report.py")
surface_report = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(surface_report)

IDENTITY = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false")
REPO_ID = 123456
SURFACE_STAGE_STUB = r"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
if args[0] == "surface":
    items = sorted(Path(args[1], "surface.txt").read_text(encoding="utf-8").splitlines())
    Path(args[2]).write_text(json.dumps({"hash": "-".join(items), "items": items}), encoding="utf-8")
elif args[0] == "surface-catalogs":
    pass
elif args[0] == "surface-diff":
    old = json.loads(Path(args[1]).read_text(encoding="utf-8"))
    new = json.loads(Path(args[2]).read_text(encoding="utf-8"))
    old_set, new_set = set(old["items"]), set(new["items"])
    changes = ([{"id": x, "kind": "removed", "class": "breaking"} for x in sorted(old_set - new_set)] +
               [{"id": x, "kind": "added", "class": "additive"} for x in sorted(new_set - old_set)])
    verdict = "breaking" if old_set - new_set else ("additive" if new_set - old_set else "identical")
    Path(args[args.index("--json") + 1]).write_text(
        json.dumps({"old": old["hash"], "new": new["hash"], "verdict": verdict, "changes": changes}), encoding="utf-8")
else:
    sys.exit(2)
"""


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _commit_files(root: Path, git, msg: str, files: dict[str, str]) -> str:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git("add", *files.keys())
    git(*IDENTITY, "commit", "-q", "-m", msg)
    return git("rev-parse", "HEAD")


def init_council_repo(root: Path) -> tuple[str, str, object]:
    git = git_in(root)
    git("init", "-q", "-b", "main")
    base_sha = _commit_files(root, git, "base council", {".github/council.txt": BASE_COUNCIL})
    head_sha = _commit_files(root, git, "head adds attacker", {".github/council.txt": f"{BASE_COUNCIL}{ATTACKER} attacker\n"})
    return base_sha, head_sha, git


class HttpFixture:
    def __init__(self, handler_fn):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self, method: str):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                status, headers, resp = handler_fn(method, self.path, self.headers, body, outer.url)
                self.send_response(status)
                for key, value in headers:
                    self.send_header(key, value)
                self.end_headers()
                if resp is not None:
                    self.wfile.write(resp)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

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


class RealGitCouncilTests(unittest.TestCase):
    def test_base_council_rejects_attacker_added_on_head(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_sha, head_sha, git = init_council_repo(root)
            ids, err = gate.owner_ids_for_base(base_sha, git)
            self.assertEqual((err, ATTACKER in ids, OWNER_1 in ids), ("", False, True))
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


class TrustedBaseDiffCliTests(unittest.TestCase):
    def _build_diverged_merge_repo(self, root: Path):
        git = git_in(root)
        git("init", "-q", "-b", "dev")
        _commit_files(root, git, "base old", {"surface.txt": "A\n"})
        base_old = git("rev-parse", "HEAD")
        base_new = _commit_files(root, git, "base adds B", {"surface.txt": "A\nB\n"})
        git("checkout", "-q", "-b", "pr", base_old)
        pr_head = _commit_files(root, git, "pr adds C", {"pr.txt": "C\n"})
        git("checkout", "-q", "dev")
        git(*IDENTITY, "merge", "-q", "--no-ff", "-m", "test merge", "pr")
        (root / "surface.txt").write_text("A\nB\nC\n", encoding="utf-8")
        git("add", "surface.txt")
        git(*IDENTITY, "commit", "-q", "--amend", "--no-edit")
        merge_sha = git("rev-parse", "HEAD")
        return git, base_new, pr_head, merge_sha

    def _run_trusted_diff(self, root: Path, git, base_sha: str, merge_sha: str, expected_head: str):
        out_dir, gh_output = root / "out", root / "github_output"
        env = {**os.environ, "RUNNER_TEMP": str(root), "GITHUB_OUTPUT": str(gh_output),
               "GITHUB_STEP_SUMMARY": str(root / "summary.md")}

        def real_unpack(sha, target):
            Path(target).mkdir(parents=True, exist_ok=True)
            (Path(target) / "surface.txt").write_text(git("show", f"{sha}:surface.txt") + "\n", encoding="utf-8")

        def fake_base_tool(_sha, work):
            return [sys.executable, python_stub(work / "base_stage.py", SURFACE_STAGE_STUB)]

        with (mock.patch.object(surface_report, "os", ScopedOs(env)),
              mock.patch.object(surface_report, "ROOT", root),
              mock.patch.object(surface_report, "git", side_effect=git),
              mock.patch.object(surface_report, "fetch_commit", return_value=None),
              mock.patch.object(surface_report, "unpack", side_effect=real_unpack),
              mock.patch.object(surface_report, "base_tool", side_effect=fake_base_tool),
              contextlib.redirect_stdout(io.StringIO()) as out):
            code = surface_report.main(["--trusted-base-diff", base_sha, merge_sha,
                                        "--expected-head-sha", expected_head, "--out-dir", str(out_dir)])
        return code, out.getvalue(), out_dir, gh_output

    def test_verified_test_merge_preserves_base_additive_hook_b(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            git, base_new, pr_head, merge_sha = self._build_diverged_merge_repo(root)
            code, out, out_dir, gh_output = self._run_trusted_diff(root, git, base_new, merge_sha, pr_head)
            self.assertEqual(code, 0, out)
            diff_bytes = (out_dir / "trusted-diff.json").read_bytes()
            doc = json.loads(diff_bytes)
            self.assertEqual(doc["verdict"], "additive")
            self.assertEqual(doc["changes"], [{"id": "C", "kind": "added", "class": "additive"}])
            parsed = dict(line.split("=", 1) for line in gh_output.read_text(encoding="utf-8").splitlines())
            self.assertEqual(parsed, {"verdict": "additive", "base_hash": "A-B", "head_hash": "A-B-C",
                                      "diff_sha256": hashlib.sha256(diff_bytes).hexdigest()})

    def test_mismatched_head_non_merge_and_invalid_sha_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            git, base_new, pr_head, merge_sha = self._build_diverged_merge_repo(root)
            code, out, _, _ = self._run_trusted_diff(root, git, base_new, merge_sha, "9" * 40)
            self.assertEqual(code, 1)
            self.assertIn("do not match expected", out)
            code, out, _, _ = self._run_trusted_diff(root, git, base_new, pr_head, pr_head)
            self.assertEqual(code, 1)
            self.assertIn("do not match expected", out)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = surface_report.main(["--trusted-base-diff", "bad-sha", "2" * 40,
                                            "--expected-head-sha", "3" * 40, "--out-dir", directory])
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
            self.assertEqual((err, verdict, breaking_ids), ("", "breaking", ["loop:entities.tick"]))


class ModApiGateCliTests(unittest.TestCase):
    def start_http(self, handler_fn) -> HttpFixture:
        srv = HttpFixture(handler_fn)
        self.addCleanup(srv.close)
        return srv

    @staticmethod
    def pr_obj(*, state="open", base_ref="dev/26.3", base_sha="1" * 40, head_sha="2" * 40,
               mergeable=True, merge_sha="3" * 40):
        return {"state": state, "mergeable": mergeable, "merge_commit_sha": merge_sha,
                "base": {"ref": base_ref, "sha": base_sha, "repo": {"full_name": REPO, "id": REPO_ID}},
                "head": {"sha": head_sha, "repo": {"full_name": "fork/sunrise"}}}

    @staticmethod
    def pr_listing(num: int, *, base_ref="dev/26.3", head_sha="2" * 40, state="open"):
        return {"number": num, "state": state,
                "base": {"ref": base_ref, "repo": {"full_name": REPO, "id": REPO_ID}},
                "head": {"sha": head_sha}}

    @staticmethod
    def json_resp(obj, status=200, headers=()):
        return status, [("Content-Type", "application/json"), *headers], json.dumps(obj).encode("utf-8")

    def test_discover_dispatch_workflow_run_artifact_and_push_pagination(self):
        self.assertEqual(cli.discover_prs(event="workflow_dispatch", repository=REPO, token="t", pr="42",
                                          github_ref="refs/heads/main", default_branch="main"), (["42"], ""))
        for bad_kw in (
            dict(pr="0", github_ref="refs/heads/main", default_branch="main"),
            dict(pr="42", github_ref="refs/heads/Main", default_branch="main"),
            dict(pr="42", github_ref="refs/heads/dev/26.3", default_branch="main"),
            dict(pr="42", default_branch="main"),
            dict(pr="42", github_ref="refs/heads/main"),
        ):
            with self.subTest(dispatch=bad_kw):
                self.assertIsNone(cli.discover_prs(event="workflow_dispatch", repository=REPO, token="t", **bad_kw)[0])

        seen_dl_auth = []
        valid_zip = _zip_bytes({"trigger.json": b'{"pr": 42}\n'})
        push_zip = _zip_bytes({"trigger.json": b'{"push_ref": "refs/heads/dev/26.3"}\n'})

        def artifact_server(artifacts, zip_bytes=valid_zip, pulls_by_branch=()):
            def handler(_m, path, headers, _b, base_url):
                if path == f"/repos/{REPO}":
                    return self.json_resp({"id": REPO_ID, "full_name": REPO})
                if path.startswith(f"/repos/{REPO}/actions/runs/555/artifacts"):
                    return self.json_resp({"artifacts": artifacts})
                if path.endswith("/zip"):
                    return 302, [("Location", f"{base_url}/blob/art.zip")], b""
                if path == "/blob/art.zip":
                    seen_dl_auth.append(headers.get("Authorization"))
                    return 200, [("Content-Type", "application/zip")], zip_bytes
                if path.startswith(f"/repos/{REPO}/pulls?"):
                    return self.json_resp(list(pulls_by_branch))
                return 404, [], b"{}"
            return self.start_http(handler)

        art = {"id": 99, "name": "mod-api-gate-pr", "expired": False,
               "size_in_bytes": len(valid_zip), "workflow_run": {"id": 555}}
        srv = artifact_server([art])
        self.assertEqual(cli.discover_prs(event="workflow_run", repository=REPO, token="secret",
                                          api_url=srv.url, run_id="555", event_prs_json="[]"), (["42"], ""))
        self.assertEqual(seen_dl_auth, [None])
        srv_empty = artifact_server([])
        self.assertEqual(cli.discover_prs(event="workflow_run", repository=REPO, token="secret",
                                          api_url=srv_empty.url, run_id="555", event_prs_json="[]"), ([], ""))
        push_art = {**art, "size_in_bytes": len(push_zip)}
        branch_prs = [self.pr_listing(10), self.pr_listing(42)]
        srv_art_push = artifact_server([push_art], push_zip, branch_prs)
        self.assertEqual(cli.discover_prs(event="workflow_run", repository=REPO, token="secret",
                                          api_url=srv_art_push.url, run_id="555", event_prs_json="[]"),
                         (["10", "42"], ""))
        bad_cases = (
            ("wrong run id", [{**art, "workflow_run": {"id": 999}}], valid_zip),
            ("expired", [{**art, "expired": True}], valid_zip),
            ("oversized metadata", [{**art, "size_in_bytes": cli.MAX_TRIGGER_ARCHIVE_BYTES + 1}], valid_zip),
            ("oversized archive", [art], _zip_bytes({"trigger.json": b" " * (cli.MAX_TRIGGER_ARCHIVE_BYTES + 5)})),
            ("path traversal", [art], _zip_bytes({"../trigger.json": b'{"pr": 42}'})),
            ("duplicate key", [art], _zip_bytes({"trigger.json": b'{"pr": 42, "pr": 43}'})),
            ("invalid push_ref", [{**art, "size_in_bytes": 40}], _zip_bytes({"trigger.json": b'{"push_ref": "refs/heads/main"}'})),
        )
        for label, artifacts, payload in bad_cases:
            with self.subTest(label=label):
                srv_bad = artifact_server(artifacts, payload)
                prs, err = cli.discover_prs(event="workflow_run", repository=REPO, token="secret",
                                            api_url=srv_bad.url, run_id="555", event_prs_json="[]")
                self.assertIsNone(prs, err)

        def push_handler(_m, path, _h, _b, base_url):
            if path == f"/repos/{REPO}":
                return self.json_resp({"id": REPO_ID, "full_name": REPO})
            if "page=2" in path:
                return self.json_resp([self.pr_listing(10)])
            if f"/repos/{REPO}/pulls?" in path:
                link = f'<{base_url}/repos/{REPO}/pulls?state=open&base=dev%2F26.3&per_page=100&page=2>; rel="next"'
                return self.json_resp([self.pr_listing(42)], headers=[("Link", link)])
            return 404, [], b"{}"

        srv_push = self.start_http(push_handler)
        self.assertEqual(cli.discover_prs(event="push", repository=REPO, token="tok",
                                          api_url=srv_push.url, push_ref="refs/heads/dev/26.3"), (["10", "42"], ""))

    def test_discover_schedule_failed_trigger_and_fail_closed_cap(self):
        sha_hit, sha_other, sha_miss = "a" * 40, "b" * 40, "c" * 40
        open_prs = [
            self.pr_listing(11, base_ref="dev/26.3", head_sha=sha_hit),
            self.pr_listing(12, base_ref="nightly/26.3", head_sha=sha_other),
            self.pr_listing(13, base_ref="release/26.3", head_sha=sha_other),
            self.pr_listing(14, base_ref="main", head_sha=sha_hit),
        ]
        push_zip = _zip_bytes({"trigger.json": b'{"push_ref": "refs/heads/dev/26.3"}\n'})
        art = {"id": 99, "name": "mod-api-gate-pr", "expired": False,
               "size_in_bytes": len(push_zip), "workflow_run": {"id": 555}}

        def handler(_m, path, _h, _b, base_url):
            if path == f"/repos/{REPO}":
                return self.json_resp({"id": REPO_ID, "full_name": REPO})
            if path.startswith(f"/repos/{REPO}/actions/runs/555/artifacts"):
                return self.json_resp({"artifacts": [art]})
            if path.endswith("/zip"):
                return 302, [("Location", f"{base_url}/blob/art.zip")], b""
            if path == "/blob/art.zip":
                return 200, [("Content-Type", "application/zip")], push_zip
            if f"base=dev%2F26.3" in path:
                return self.json_resp([self.pr_listing(1), self.pr_listing(2), self.pr_listing(3)])
            if path.startswith(f"/repos/{REPO}/pulls?"):
                return self.json_resp(open_prs)
            return 404, [], b"{}"

        srv = self.start_http(handler)
        self.assertEqual(cli.discover_prs(event="schedule", repository=REPO, token="tok", api_url=srv.url),
                         (["11", "12", "13"], ""))
        self.assertEqual(cli.discover_prs(event="workflow_run", repository=REPO, token="tok", api_url=srv.url,
                                          run_id="555", event_prs_json="[]", run_conclusion="failure",
                                          run_head_sha=sha_hit), (["11"], ""))
        self.assertEqual(cli.discover_prs(event="workflow_run", repository=REPO, token="tok", api_url=srv.url,
                                          run_id="555", event_prs_json="[]", run_conclusion="failure",
                                          run_head_sha=sha_miss), (["11", "12", "13"], ""))
        cap_cases = (
            ("schedule", dict(event="schedule")),
            ("push", dict(event="push", push_ref="refs/heads/dev/26.3")),
            ("workflow_run event_prs", dict(event="workflow_run", run_id="555",
                                            event_prs_json='[{"number":1},{"number":2},{"number":3}]')),
            ("workflow_run trigger push_ref", dict(event="workflow_run", run_id="555", event_prs_json="[]")),
            ("workflow_run failure fallback", dict(event="workflow_run", run_id="555", event_prs_json="[]",
                                                   run_conclusion="failure", run_head_sha=sha_miss)),
        )
        for label, kwargs in cap_cases:
            with self.subTest(label=label):
                prs, err = cli.discover_prs(repository=REPO, token="tok", api_url=srv.url, max_prs=2, **kwargs)
                self.assertIsNone(prs)
                self.assertIn("exceeding cap 2", err)

    def test_discover_failed_push_uses_run_event_and_head_branch(self):
        pushed_tip, other_sha = "d" * 40, "e" * 40
        branch_prs = [
            self.pr_listing(10, base_ref="dev/26.3", head_sha=other_sha),
            self.pr_listing(11, base_ref="dev/26.3", head_sha=other_sha),
        ]
        all_open = [
            *branch_prs,
            self.pr_listing(12, base_ref="nightly/26.3", head_sha=other_sha),
            self.pr_listing(99, base_ref="release/26.3", head_sha=pushed_tip),
        ]

        def handler(_m, path, _h, _b, _u):
            if path == f"/repos/{REPO}":
                return self.json_resp({"id": REPO_ID, "full_name": REPO})
            if "base=dev%2F26.3" in path:
                return self.json_resp(branch_prs)
            if path.startswith(f"/repos/{REPO}/pulls?"):
                return self.json_resp(all_open)
            return 404, [], b"{}"

        srv = self.start_http(handler)
        self.assertEqual(
            cli.discover_prs(event="workflow_run", repository=REPO, token="tok", api_url=srv.url,
                             run_id="555", event_prs_json='[{"number":99}]', run_conclusion="failure",
                             run_head_sha=pushed_tip, run_event="push", run_head_branch="dev/26.3"),
            (["10", "11"], ""),
        )
        for bad_branch in ("", "main"):
            with self.subTest(run_head_branch=bad_branch):
                self.assertEqual(
                    cli.discover_prs(event="workflow_run", repository=REPO, token="tok", api_url=srv.url,
                                     run_id="555", event_prs_json="[]", run_conclusion="failure",
                                     run_head_sha=pushed_tip, run_event="push", run_head_branch=bad_branch),
                    (["10", "11", "12", "99"], ""),
                )

    def test_status_context_is_collision_free_under_casefold(self):
        self.assertEqual(cli.status_context("dev/26.3"), "mod-api-gate/dev/26.3")
        branches = ("dev/Foo", "dev/foo", "dev/FOO", "dev/26.3#1", "dev/café")
        folded = [cli.status_context(b).casefold() for b in branches]
        self.assertEqual(len(set(folded)), len(branches))

    def test_resolve_pr_invalidate_pending_main_and_conflict(self):
        base_sha, head_sha, merge_sha = "1" * 40, "2" * 40, "3" * 40
        posted = []

        def make_srv(pr_data, live_base=base_sha, branch="dev/26.3"):
            enc_branch = branch.replace("/", "%2F")

            def handler(method, path, _h, body, _u):
                if method == "POST" and path == f"/repos/{REPO}/statuses/{head_sha}":
                    posted.append(json.loads(body))
                    return self.json_resp({}, status=201)
                if path == f"/repos/{REPO}/pulls/{PR}":
                    return self.json_resp(pr_data)
                if path == f"/repos/{REPO}/git/commits/{merge_sha}":
                    return self.json_resp({"sha": merge_sha, "parents": [{"sha": base_sha}, {"sha": head_sha}]})
                if path == f"/repos/{REPO}/git/ref/heads/{enc_branch}":
                    return self.json_resp({"ref": f"refs/heads/{branch}", "object": {"type": "commit", "sha": live_base}})
                return 404, [], b"{}"
            return self.start_http(handler)

        env = {k: v for k, v in os.environ.items() if k != "GITHUB_OUTPUT"}
        env["GH_TOKEN"] = "tok"
        srv = make_srv(self.pr_obj())
        with mock.patch.object(cli, "os", ScopedOs(env)), contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.main(["resolve-pr", "--repository", REPO, "--pr", PR, "--api-url", srv.url,
                             "--invalidate-pending", "--target-url", "https://github.com/run/1"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("active=true", out.getvalue())
        self.assertEqual([(p["context"], p["state"]) for p in posted], [("mod-api-gate/dev/26.3", "pending")])

        for branch in ("release/26.3", "nightly/26.3"):
            posted.clear()
            srv_br = make_srv(self.pr_obj(base_ref=branch), branch=branch)
            outputs, err = cli.resolve_pr_live(repository=REPO, pr_number=PR, token="tok",
                                               api_url=srv_br.url, invalidate_pending=True)
            self.assertEqual((err, outputs["active"]), ("", "true"))
            self.assertEqual([(p["context"], p["state"]) for p in posted], [(f"mod-api-gate/{branch}", "pending")])

        posted.clear()
        srv_main = make_srv(self.pr_obj(base_ref="main"))
        outputs, err = cli.resolve_pr_live(repository=REPO, pr_number=PR, token="tok", api_url=srv_main.url,
                                           invalidate_pending=True)
        self.assertEqual((err, outputs["active"], posted), ("", "false", []))

        srv_conflict = make_srv(self.pr_obj(mergeable=False, merge_sha=None))
        with mock.patch.object(cli, "os", ScopedOs(env)), contextlib.redirect_stderr(io.StringIO()) as err_out:
            code = cli.main(["resolve-pr", "--repository", REPO, "--pr", PR, "--api-url", srv_conflict.url,
                             "--invalidate-pending"])
        self.assertEqual(code, 1)
        self.assertIn("conflicts with live base", err_out.getvalue())
        self.assertEqual([(p["context"], p["state"]) for p in posted],
                         [("mod-api-gate/dev/26.3", "pending"), ("mod-api-gate/dev/26.3", "failure")])

    def test_publish_status_revocation_retargeting_and_base_move(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_sha, head_sha, git = init_council_repo(root)
            merge_sha = "3" * 40
            state = {"base_ref": "dev/26.3", "live_base": base_sha,
                     "reviews": [review(OWNER_1, "owner1", "APPROVED", head_sha)], "posted": []}

            def handler(method, path, _h, body, _u):
                if method == "POST" and path == f"/repos/{REPO}/statuses/{head_sha}":
                    state["posted"].append(json.loads(body))
                    return self.json_resp({}, status=201)
                if path == f"/repos/{REPO}/pulls/{PR}":
                    return self.json_resp(self.pr_obj(base_ref=state["base_ref"], base_sha=base_sha,
                                                      head_sha=head_sha, merge_sha=merge_sha))
                if path.startswith(f"/repos/{REPO}/pulls?"):
                    return self.json_resp([self.pr_listing(int(PR), base_ref=state["base_ref"], head_sha=head_sha)])
                if path == f"/repos/{REPO}/git/commits/{merge_sha}":
                    return self.json_resp({"sha": merge_sha, "parents": [{"sha": base_sha}, {"sha": head_sha}]})
                if path == f"/repos/{REPO}/git/ref/heads/dev%2F26.3":
                    return self.json_resp({"ref": "refs/heads/dev/26.3",
                                           "object": {"type": "commit", "sha": state["live_base"]}})
                if path.startswith(f"/repos/{REPO}/pulls/{PR}/reviews"):
                    return self.json_resp(state["reviews"])
                return 404, [], b"{}"

            srv = self.start_http(handler)
            pub = lambda: cli.publish_status(
                repository=REPO, pr_number=PR, repo_id=REPO_ID, base_ref="dev/26.3", base_sha=base_sha,
                head_sha=head_sha, surface_result="success", gate_result="success", verdict="breaking",
                target_url="https://github.com/run/2", token="tok", git_text=git, api_url=srv.url)

            self.assertEqual(pub()[0], 0)
            self.assertEqual((state["posted"][-1]["context"], state["posted"][-1]["state"]),
                             ("mod-api-gate/dev/26.3", "success"))
            # Fork review dismissed -> invalidate-pending -> publish-status refuses success.
            state["reviews"] = [review(OWNER_1, "owner1", "DISMISSED", head_sha)]
            cli.resolve_pr_live(repository=REPO, pr_number=PR, token="tok", api_url=srv.url, invalidate_pending=True)
            self.assertEqual((state["posted"][-1]["context"], state["posted"][-1]["state"]),
                             ("mod-api-gate/dev/26.3", "pending"))
            self.assertEqual(pub()[0], 1)
            self.assertEqual(state["posted"][-1]["state"], "failure")
            # Retargeting mid-run -> failure.
            state["reviews"] = [review(OWNER_1, "owner1", "APPROVED", head_sha)]
            state["base_ref"] = "release/26.3"
            self.assertEqual(pub()[0], 1)
            self.assertEqual(state["posted"][-1]["state"], "failure")
            # Base branch moved mid-run -> failure.
            state["base_ref"], state["live_base"] = "dev/26.3", "4" * 40
            self.assertEqual(pub()[0], 1)
            self.assertEqual(state["posted"][-1]["state"], "failure")
            # Mid-run CHANGES_REQUESTED revocation -> failure.
            state["live_base"] = base_sha
            state["reviews"].append(review(OWNER_2, "owner2", "CHANGES_REQUESTED", head_sha))
            self.assertEqual(pub()[0], 1)
            self.assertEqual(state["posted"][-1]["state"], "failure")

    def test_publish_status_target_bound_contexts_and_sibling_prs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_sha, head_sha, git = init_council_repo(root)
            merge_sha = "3" * 40
            posted, review_calls = [], []
            reviews_by_pr = {"77": [review(OWNER_1, "owner1", "APPROVED", head_sha)], "78": []}
            prs_by_num = {
                "77": self.pr_obj(base_ref="dev/26.3", base_sha=base_sha, head_sha=head_sha, merge_sha=merge_sha),
                "78": self.pr_obj(base_ref="dev/26.3", base_sha=base_sha, head_sha=head_sha, merge_sha=merge_sha),
            }
            listings = [self.pr_listing(77, base_ref="dev/26.3", head_sha=head_sha),
                        self.pr_listing(78, base_ref="dev/26.3", head_sha=head_sha)]

            def handler(method, path, _h, body, _u):
                if method == "POST" and path == f"/repos/{REPO}/statuses/{head_sha}":
                    posted.append(json.loads(body))
                    return self.json_resp({}, status=201)
                for num, obj in prs_by_num.items():
                    if path == f"/repos/{REPO}/pulls/{num}":
                        return self.json_resp(obj)
                    if path.startswith(f"/repos/{REPO}/pulls/{num}/reviews"):
                        review_calls.append(num)
                        return self.json_resp(reviews_by_pr[num])
                if path.startswith(f"/repos/{REPO}/pulls?"):
                    return self.json_resp(listings)
                if path == f"/repos/{REPO}/git/commits/{merge_sha}":
                    return self.json_resp({"sha": merge_sha, "parents": [{"sha": base_sha}, {"sha": head_sha}]})
                if path.startswith(f"/repos/{REPO}/git/ref/heads/"):
                    ref_name = path.removeprefix(f"/repos/{REPO}/git/ref/heads/").replace("%2F", "/")
                    return self.json_resp({"ref": f"refs/heads/{ref_name}", "object": {"type": "commit", "sha": base_sha}})
                return 404, [], b"{}"

            srv = self.start_http(handler)
            pub = lambda pr_num, branch, verdict="breaking": cli.publish_status(
                repository=REPO, pr_number=pr_num, repo_id=REPO_ID, base_ref=branch, base_sha=base_sha,
                head_sha=head_sha, surface_result="success", gate_result="success", verdict=verdict,
                target_url="https://github.com/run/3", token="tok", git_text=git, api_url=srv.url)

            # Shared (head_sha, dev/26.3) breaking: sibling #78 unapproved downgrades #77.
            code, out = pub("77", "dev/26.3", "breaking")
            self.assertEqual(code, 1, out)
            self.assertEqual((posted[-1]["context"], posted[-1]["state"]), ("mod-api-gate/dev/26.3", "failure"))
            self.assertIn("sibling PR #78", posted[-1]["description"])

            # Both #77 and #78 approved -> success on mod-api-gate/dev/26.3.
            reviews_by_pr["78"] = [review(OWNER_2, "owner2", "APPROVED", head_sha)]
            code, out = pub("77", "dev/26.3", "breaking")
            self.assertEqual(code, 0, out)
            self.assertEqual((posted[-1]["context"], posted[-1]["state"]), ("mod-api-gate/dev/26.3", "success"))

            # Additive with sibling #78 open -> verifies metadata with zero review API calls.
            review_calls.clear()
            code, out = pub("77", "dev/26.3", "additive")
            self.assertEqual((code, review_calls), (0, []))
            self.assertEqual((posted[-1]["context"], posted[-1]["state"]), ("mod-api-gate/dev/26.3", "success"))

            # Same head_sha targeting different branches gets independent contexts.
            prs_by_num["78"] = self.pr_obj(base_ref="release/26.3", base_sha=base_sha, head_sha=head_sha, merge_sha=merge_sha)
            for pr_num, branch in (("77", "dev/26.3"), ("78", "release/26.3")):
                listings[:] = [self.pr_listing(int(pr_num), base_ref=branch, head_sha=head_sha)]
                self.assertEqual(pub(pr_num, branch, "breaking")[0], 0)
            prs_by_num["78"] = self.pr_obj(base_ref="nightly/26.3", base_sha=base_sha, head_sha=head_sha, merge_sha=merge_sha)
            listings[:] = [self.pr_listing(78, base_ref="nightly/26.3", head_sha=head_sha)]
            self.assertEqual(pub("78", "nightly/26.3", "additive")[0], 0)
            self.assertEqual([(p["context"], p["state"]) for p in posted[-3:]], [
                ("mod-api-gate/dev/26.3", "success"),
                ("mod-api-gate/release/26.3", "success"),
                ("mod-api-gate/nightly/26.3", "success"),
            ])

    def test_publish_status_skip_if_unchanged_and_fail_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_sha, head_sha, git = init_council_repo(root)
            merge_sha, long_ref = "3" * 40, "dev/" + "x" * 115
            ctx = cli.status_context(long_ref)
            ok_desc = f"PR #{PR} -> {long_ref} ({base_sha[:9]}..{head_sha[:9]}): breaking"[:140]
            self.assertEqual(len(ok_desc), 140)
            state = {"reviews": [review(OWNER_1, "owner1", "APPROVED", head_sha)], "posted": [],
                     "status_code": 200, "statuses": []}

            def handler(method, path, _h, body, _u):
                if method == "POST" and path == f"/repos/{REPO}/statuses/{head_sha}":
                    state["posted"].append(json.loads(body))
                    return self.json_resp({}, status=201)
                if path == f"/repos/{REPO}/commits/{head_sha}/status":
                    return self.json_resp({"statuses": state["statuses"]}, status=state["status_code"])
                if path == f"/repos/{REPO}/pulls/{PR}":
                    return self.json_resp(self.pr_obj(base_ref=long_ref, base_sha=base_sha,
                                                      head_sha=head_sha, merge_sha=merge_sha))
                if path.startswith(f"/repos/{REPO}/pulls?"):
                    return self.json_resp([self.pr_listing(int(PR), base_ref=long_ref, head_sha=head_sha)])
                if path == f"/repos/{REPO}/git/commits/{merge_sha}":
                    return self.json_resp({"sha": merge_sha, "parents": [{"sha": base_sha}, {"sha": head_sha}]})
                if path == f"/repos/{REPO}/git/ref/heads/{long_ref.replace('/', '%2F')}":
                    return self.json_resp({"ref": f"refs/heads/{long_ref}",
                                           "object": {"type": "commit", "sha": base_sha}})
                if path.startswith(f"/repos/{REPO}/pulls/{PR}/reviews"):
                    return self.json_resp(state["reviews"])
                return 404, [], b"{}"

            srv = self.start_http(handler)
            pub = lambda surface="success": cli.publish_status(
                repository=REPO, pr_number=PR, repo_id=REPO_ID, base_ref=long_ref, base_sha=base_sha,
                head_sha=head_sha, surface_result=surface, gate_result="success", verdict="breaking",
                target_url="https://github.com/run/9", token="tok", git_text=git, api_url=srv.url,
                skip_if_unchanged=True)

            # Matching context (different case), state, and 140-char normalized description skips write.
            state["statuses"] = [{"context": ctx.upper(), "state": "success", "description": ok_desc}]
            self.assertEqual((pub()[0], state["posted"]), (0, []))
            fail_desc = " ".join(f"PR #{PR} -> {long_ref}: surface=failure\n err, gate=success".split())[:140]
            state["statuses"] = [{"context": ctx.upper(), "state": "failure", "description": fail_desc}]
            self.assertEqual((pub(surface="failure\n  err")[0], state["posted"]), (0, []))

            # State change (approval revoked) writes failure.
            state["statuses"] = [{"context": ctx, "state": "success", "description": ok_desc}]
            state["reviews"] = []
            self.assertEqual((pub()[0], len(state["posted"]), state["posted"][-1]["state"]), (1, 1, "failure"))

            # Description change, absent status, and combined-status API error all write.
            state["reviews"] = [review(OWNER_1, "owner1", "APPROVED", head_sha)]
            old_desc = f"PR #{PR} -> {long_ref} ({'9' * 9}..{head_sha[:9]}): breaking"[:140]
            for label, code_http, entries in (
                ("description changed", 200, [{"context": ctx, "state": "success", "description": old_desc}]),
                ("status absent", 200, []),
                ("api error", 500, []),
            ):
                with self.subTest(case=label):
                    state["posted"].clear()
                    state["status_code"], state["statuses"] = code_http, entries
                    self.assertEqual((pub()[0], len(state["posted"]), state["posted"][-1]["state"]), (0, 1, "success"))

    def test_publish_status_sibling_reconcile_dedup_across_ticks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_sha, head_sha, git = init_council_repo(root)
            merge_sha, ctx = "3" * 40, cli.status_context("dev/26.3")
            state = {"posted": [], "statuses": [],
                     "reviews": {"77": [review(OWNER_1, "owner1", "APPROVED", head_sha)],
                                 "78": [review(OWNER_2, "owner2", "APPROVED", head_sha)]}}

            def handler(method, path, _h, body, _u):
                if method == "POST" and path == f"/repos/{REPO}/statuses/{head_sha}":
                    payload = json.loads(body)
                    state["posted"].append(payload)
                    state["statuses"] = [{"context": payload["context"], "state": payload["state"],
                                          "description": payload["description"]}]
                    return self.json_resp({}, status=201)
                if path == f"/repos/{REPO}/commits/{head_sha}/status":
                    return self.json_resp({"statuses": state["statuses"]})
                for num in ("77", "78"):
                    if path == f"/repos/{REPO}/pulls/{num}":
                        return self.json_resp(self.pr_obj(base_ref="dev/26.3", base_sha=base_sha,
                                                          head_sha=head_sha, merge_sha=merge_sha))
                    if path.startswith(f"/repos/{REPO}/pulls/{num}/reviews"):
                        return self.json_resp(state["reviews"][num])
                if path.startswith(f"/repos/{REPO}/pulls?"):
                    return self.json_resp([self.pr_listing(77, base_ref="dev/26.3", head_sha=head_sha),
                                           self.pr_listing(78, base_ref="dev/26.3", head_sha=head_sha)])
                if path == f"/repos/{REPO}/git/commits/{merge_sha}":
                    return self.json_resp({"sha": merge_sha, "parents": [{"sha": base_sha}, {"sha": head_sha}]})
                if path == f"/repos/{REPO}/git/ref/heads/dev%2F26.3":
                    return self.json_resp({"ref": "refs/heads/dev/26.3",
                                           "object": {"type": "commit", "sha": base_sha}})
                return 404, [], b"{}"

            srv = self.start_http(handler)
            pub = lambda pr_num, verdict="breaking": cli.publish_status(
                repository=REPO, pr_number=pr_num, repo_id=REPO_ID, base_ref="dev/26.3", base_sha=base_sha,
                head_sha=head_sha, surface_result="success", gate_result="success", verdict=verdict,
                target_url="https://github.com/run/10", token="tok", git_text=git, api_url=srv.url,
                skip_if_unchanged=True)

            for verdict in ("breaking", "additive"):
                with self.subTest(verdict=verdict):
                    state["posted"].clear()
                    state["statuses"] = []
                    for _ in range(3):
                        for pr_num in ("77", "78"):
                            self.assertEqual(pub(pr_num, verdict)[0], 0)
                    want_desc = f"PRs #77,#78 -> dev/26.3 ({base_sha[:9]}..{head_sha[:9]}): {verdict}"
                    self.assertEqual([(p["context"], p["state"], p["description"]) for p in state["posted"]],
                                     [(ctx, "success", want_desc)])

            state["posted"].clear()
            state["statuses"] = [{"context": ctx, "state": "success",
                                  "description": f"PRs #77,#78 -> dev/26.3 ({base_sha[:9]}..{head_sha[:9]}): breaking"}]
            state["reviews"]["78"] = []
            outs = []
            for _ in range(3):
                for pr_num in ("77", "78"):
                    code, out = pub(pr_num, "breaking")
                    self.assertEqual(code, 1, out)
                    outs.append(out)
            self.assertEqual(len(state["posted"]), 1)
            self.assertEqual((state["posted"][0]["context"], state["posted"][0]["state"]), (ctx, "failure"))
            self.assertIn("sibling PR #78", state["posted"][0]["description"])
            self.assertIn("no org-owner approval", outs[1])

    def test_resolve_pr_reconcile_publishes_failure_without_pending_and_dedups(self):
        base_sha, head_sha, ctx = "1" * 40, "2" * 40, cli.status_context("dev/26.3")
        state = {"posted": [], "statuses": [{"context": ctx, "state": "success",
                                             "description": f"PR #{PR} -> dev/26.3 (ok)"}]}

        def handler(method, path, _h, body, _u):
            if method == "POST" and path == f"/repos/{REPO}/statuses/{head_sha}":
                payload = json.loads(body)
                state["posted"].append(payload)
                state["statuses"] = [{"context": payload["context"], "state": payload["state"],
                                      "description": payload["description"]}]
                return self.json_resp({}, status=201)
            if path == f"/repos/{REPO}/commits/{head_sha}/status":
                return self.json_resp({"statuses": state["statuses"]})
            if path == f"/repos/{REPO}/pulls/{PR}":
                return self.json_resp(self.pr_obj(base_sha=base_sha, head_sha=head_sha, mergeable=False, merge_sha=None))
            if path == f"/repos/{REPO}/git/ref/heads/dev%2F26.3":
                return self.json_resp({"ref": "refs/heads/dev/26.3", "object": {"type": "commit", "sha": base_sha}})
            return 404, [], b"{}"

        srv = self.start_http(handler)
        outputs, err = cli.resolve_pr_live(repository=REPO, pr_number=PR, token="tok", api_url=srv.url,
                                           invalidate_pending=False, publish_failure=True, skip_if_unchanged=True)
        self.assertIsNone(outputs)
        self.assertIn("conflicts with live base", err)
        self.assertEqual([(p["context"], p["state"]) for p in state["posted"]], [(ctx, "failure")])

        state["posted"].clear()
        outputs, err = cli.resolve_pr_live(repository=REPO, pr_number=PR, token="tok", api_url=srv.url,
                                           invalidate_pending=False, publish_failure=True, skip_if_unchanged=True)
        self.assertIsNone(outputs)
        self.assertIn("conflicts with live base", err)
        self.assertEqual(state["posted"], [])

    def test_check_cli_enforces_digest_and_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_sha, head_sha, _git = init_council_repo(root)
            add_bytes = json.dumps(DIFF_ADDITIVE).encode("utf-8")
            (root / "add.json").write_bytes(add_bytes)
            add_sha = hashlib.sha256(add_bytes).hexdigest()
            brk_bytes = json.dumps(DIFF_BREAKING).encode("utf-8")
            (root / "brk.json").write_bytes(brk_bytes)
            brk_sha = hashlib.sha256(brk_bytes).hexdigest()
            (root / "tampered.json").write_bytes(add_bytes + b" ")
            srv = self.start_http(lambda _m, _p, _h, _b, _u: self.json_resp(
                [review(OWNER_1, "owner1", "APPROVED", head_sha)]))
            env = {k: v for k, v in os.environ.items() if k != "GITHUB_OUTPUT"}
            env.update({"GH_TOKEN": "tok", "GITHUB_STEP_SUMMARY": str(root / "summary.md")})
            base_args = ["check", "--event", "workflow_run", "--base-ref", "dev/26.3", "--pr", PR,
                         "--repo-id", str(REPO_ID), "--base-sha", base_sha, "--head-sha", head_sha,
                         "--repository", REPO, "--api-url", srv.url]
            with mock.patch.object(cli, "_ROOT", root), mock.patch.object(cli, "os", ScopedOs(env)):
                for path, digest, extra, want in (
                    ("add.json", add_sha, ["--expected-old-hash", OLD_HASH, "--expected-new-hash", NEW_HASH], 0),
                    ("brk.json", brk_sha, ["--expected-old-hash", OLD_HASH, "--expected-new-hash", NEW_HASH], 0),
                    ("tampered.json", add_sha, [], 1),
                ):
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        code = cli.main([*base_args, "--diff-json", str(root / path),
                                         "--expected-diff-sha256", digest, *extra])
                    self.assertEqual(code, want, out.getvalue())
                    if want == 1:
                        self.assertIn("SHA-256 mismatch", out.getvalue())


class ModApiGateWorkflowContractTests(unittest.TestCase):
    def _load(self, name: str):
        return yaml.load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)

    def test_trigger_workflow_is_minimal_and_has_no_concurrency_or_checkout(self):
        doc = self._load("mod-api-gate-trigger.yml")
        self.assertEqual(doc["on"]["push"]["branches"], ["dev/*", "nightly/*", "release/*"])
        self.assertIn("edited", doc["on"]["pull_request"]["types"])
        self.assertEqual(doc["on"]["pull_request_review"]["types"], ["submitted", "dismissed"])
        self.assertNotIn("concurrency", doc)
        self.assertEqual(doc["permissions"], {"contents": "read"})
        signal = doc["jobs"]["signal"]
        self.assertNotIn("concurrency", signal)
        self.assertIn("github.event.changes.base != null", signal["if"])
        self.assertEqual(signal["runs-on"], "ubuntu-latest")
        self.assertFalse(any(s.get("uses", "").startswith("actions/checkout") for s in signal["steps"]))
        upload = next(s for s in signal["steps"] if s.get("uses", "").startswith("actions/upload-artifact"))
        self.assertEqual(upload["with"]["name"], "mod-api-gate-pr")
        self.assertEqual(upload["with"]["path"], "trigger.json")

    def test_orchestrator_workflow_only_uses_trusted_default_branch_events(self):
        doc = self._load("mod-api-gate.yml")
        self.assertEqual(set(doc["on"]), {"workflow_run", "schedule", "workflow_dispatch"})
        self.assertNotIn("push", doc["on"])
        self.assertEqual(doc["on"]["workflow_run"]["workflows"], ["mod-api-gate-trigger"])
        self.assertTrue(doc["on"]["schedule"])
        default_guard = "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
        discover, evaluate = doc["jobs"]["discover"], doc["jobs"]["evaluate"]
        self.assertIn(default_guard, discover["if"])
        self.assertNotIn("conclusion == 'success'", discover["if"])
        self.assertEqual(discover["outputs"]["ref_ok"], "${{ steps.discover.outputs.ref_ok }}")
        discover_step = next(s for s in discover["steps"] if "mod_api_gate_cli.py" in s.get("run", ""))
        discover_env, run_cmd = discover_step["env"], discover_step["run"]
        self.assertEqual(discover_env["RUN_EVENT"], "${{ github.event.workflow_run.event }}")
        self.assertEqual(discover_env["RUN_HEAD_BRANCH"], "${{ github.event.workflow_run.head_branch }}")
        for flag in ("--run-conclusion", "--run-head-sha", '--run-event "$RUN_EVENT"',
                     '--run-head-branch "$RUN_HEAD_BRANCH"', '--github-ref "$GITHUB_REF"',
                     '--default-branch "$DEFAULT_BRANCH"'):
            self.assertIn(flag, run_cmd)
        self.assertIn(default_guard, evaluate["if"])
        self.assertIn("needs.discover.outputs.ref_ok == 'true'", evaluate["if"])
        self.assertEqual(evaluate["uses"], "./.github/workflows/mod-api-gate-pr.yml")
        self.assertEqual(evaluate["strategy"]["matrix"]["pr"], "${{ fromJson(needs.discover.outputs.prs) }}")
        self.assertEqual(evaluate["with"]["reconcile"], "${{ github.event_name == 'schedule' }}")

    def test_no_release_env_or_sunny_app_across_mod_api_gate_workflows(self):
        for name in ("mod-api-gate-trigger.yml", "mod-api-gate.yml", "mod-api-gate-pr.yml"):
            with self.subTest(workflow=name):
                raw = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
                self.assertNotIn("SUNNY_APP", raw)
                doc = self._load(name)
                for job in doc["jobs"].values():
                    self.assertNotEqual(job.get("environment"), "release")

    def test_reusable_pr_workflow_enforces_privilege_and_checkout_boundaries(self):
        doc = self._load("mod-api-gate-pr.yml")
        self.assertEqual(set(doc["on"]), {"workflow_call"})
        reconcile_input = doc["on"]["workflow_call"]["inputs"]["reconcile"]
        self.assertEqual((reconcile_input["type"], reconcile_input["required"], reconcile_input["default"]),
                         ("boolean", "false", "false"))
        jobs = doc["jobs"]
        resolve_step = jobs["resolve"]["steps"][-1]
        self.assertEqual(resolve_step["env"]["RECONCILE"], "${{ inputs.reconcile }}")
        resolve_lines = [line.strip() for line in resolve_step["run"].splitlines() if line.strip()]
        self.assertTrue(any(line.startswith("args=(") and "--publish-failure" in line for line in resolve_lines))
        if_idx = resolve_lines.index('if [ "$RECONCILE" != true ]; then')
        else_idx = resolve_lines.index("else")
        fi_idx = resolve_lines.index("fi")
        self.assertTrue(any("--invalidate-pending" in line for line in resolve_lines[if_idx + 1:else_idx]))
        self.assertFalse(any("--skip-if-unchanged" in line for line in resolve_lines[if_idx + 1:else_idx]))
        self.assertTrue(any("--skip-if-unchanged" in line for line in resolve_lines[else_idx + 1:fi_idx]))
        self.assertFalse(any("--invalidate-pending" in line for line in resolve_lines[else_idx + 1:fi_idx]))
        for name, job in jobs.items():
            with self.subTest(job=name):
                self.assertEqual(job["runs-on"], "ubuntu-latest")
                for step in job.get("steps", []):
                    if step.get("uses") == "actions/checkout@v4":
                        self.assertEqual(step["with"]["ref"], "${{ github.event.repository.default_branch }}")
                        self.assertEqual(step["with"]["persist-credentials"], "false")
        surface = jobs["mod-api-surface"]
        self.assertNotIn("permissions", surface)
        for step in surface["steps"]:
            self.assertNotIn("GH_TOKEN", step.get("env", {}))
            self.assertNotIn("GH_TOKEN", step.get("run", ""))
        gate_job = jobs["mod-api-gate"]
        self.assertEqual(gate_job["permissions"], {"contents": "read", "pull-requests": "read"})
        self.assertIn("needs.mod-api-surface.result != 'success'", gate_job["steps"][0]["if"])
        self.assertEqual(gate_job["steps"][0]["run"], "exit 1")
        for step in gate_job["steps"]:
            self.assertNotIn("cargo", step.get("run", ""))
        status = jobs["mod-api-status"]
        self.assertIn("always()", status["if"])
        self.assertEqual(status["permissions"], {"contents": "read", "pull-requests": "read", "statuses": "write"})
        status_step = status["steps"][-1]
        self.assertEqual(status_step["env"]["RECONCILE"], "${{ inputs.reconcile }}")
        self.assertIn('if [ "$RECONCILE" = true ]; then', status_step["run"])
        self.assertIn("--skip-if-unchanged", status_step["run"])
        self.assertIn("mod_api_gate_cli.py publish-status", status_step["run"])


if __name__ == "__main__":
    unittest.main()
