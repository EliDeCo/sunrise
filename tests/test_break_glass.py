"""Regression tests pinning D1 (protect-and-drop-break-glass): retired helpers stay gone and entry points fail closed."""
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests.test_release_branches import workflow
from tools import release_train as train
from tools.ci import nightly

REPO_ROOT = Path(train.__file__).resolve().parent.parent

RETIRED_TRAIN_ATTRS = (
    "BREAK_GLASS_ALWAYS",
    "BREAK_GLASS_LEGS",
    "BREAK_GLASS_APPROVERS",
    "JUDGES",
    "DEPENDENCY_KINDS",
    "manifest",
    "judge_graph",
    "locked_closure",
    "changed_since",
    "break_glass_legs",
    "break_glass_runs",
    "legs_passed",
    "full_dailies",
    "newest_full_daily",
    "break_glass_problems",
    "break_glass_approvals",
)

RETIRED_NIGHTLY_ATTRS = (
    "BREAK_GLASS_SECTION",
    "break_glass_legs",
    "break_glass_notes",
)


class BreakGlassRetiredTests(unittest.TestCase):
    def test_retired_helpers_and_constants_are_absent(self):
        for name in RETIRED_TRAIN_ATTRS:
            with self.subTest(module="tools.release_train", name=name):
                self.assertFalse(hasattr(train, name))
        for name in RETIRED_NIGHTLY_ATTRS:
            with self.subTest(module="tools.ci.nightly", name=name):
                self.assertFalse(hasattr(nightly, name))

    def test_release_head_fails_closed(self):
        clean_env = {k: v for k, v in os.environ.items() if k != "BREAK_GLASS"}
        cases = (
            ("daily=False", {"daily": False}, {}),
            ("break_glass=True", {"break_glass": True}, {}),
            ("BREAK_GLASS=true", {}, {"BREAK_GLASS": "true"}),
            ("BREAK_GLASS=false", {}, {"BREAK_GLASS": "false"}),
            ("BREAK_GLASS=empty", {}, {"BREAK_GLASS": ""}),
        )
        for label, kwargs, extra_env in cases:
            with self.subTest(case=label), mock.patch.dict(os.environ, {**clean_env, **extra_env}, clear=True):
                with self.assertRaisesRegex(SystemExit, "break-glass releases are disabled"):
                    train.release_head(**kwargs)

    def test_break_glass_approvals_cli_fails_closed(self):
        result = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools/release_train.py"), "break-glass-approvals"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_workflows_have_no_break_glass_inputs_jobs_or_environments(self):
        for name in ("nightly-build.yml", "daily.yml"):
            with self.subTest(workflow=name):
                wf = workflow(name)
                dispatch = wf["on"].get("workflow_dispatch") or {}
                inputs = dispatch.get("inputs") or {}
                self.assertNotIn("break_glass", inputs)
                for job_name, job in (wf.get("jobs") or {}).items():
                    self.assertFalse(job_name.startswith("break-glass"), job_name)
                    env = job.get("environment") or ""
                    env_name = env.get("name", "") if isinstance(env, dict) else str(env)
                    self.assertNotIn("break-glass-", env_name, job_name)


if __name__ == "__main__":
    unittest.main()
