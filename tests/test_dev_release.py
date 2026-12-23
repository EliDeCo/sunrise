"""Dev builds: release.yml kind dev builds a commit of main with the gate green and publishes it under its
own tag, never as the Nightly and never moving `daily-green`."""
import base64
import datetime as dt
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_ci_concurrency import ROOT
from tools.ci import nightly
from tools.ci import vendored_yaml

yaml = vendored_yaml.load()

WORKFLOWS = ROOT / ".github/workflows"


def load(name):
    return yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


class ReleaseDevTests(unittest.TestCase):
    def setUp(self):
        self.workflow = load("release.yml")
        self.jobs = self.workflow["jobs"]
        self.dev = {name: job for name, job in self.jobs.items() if name.startswith("dev")}

    def test_only_main_without_dry_run_publishes(self):
        mode = self.jobs["decide"]["steps"][1]
        self.assertEqual(mode["run"], 'python3 tools/release_train.py authorize --publish-kind "$KIND" --dry-run "$DRY_INPUT"')
        self.assertEqual(
            mode["env"],
            {
                "KIND": "${{ inputs.kind }}",
                "DRY_INPUT": "${{ inputs.dry_run }}",
                "VERSIONED_26_3_TAGS": "${{ vars.VERSIONED_26_3_TAGS }}",
            },
        )
        self.assertEqual(self.workflow["on"]["workflow_dispatch"]["inputs"]["dry_run"]["default"], "true")
        run = self.dev["dev"]["steps"][0]["run"]
        self.assertIn('-f dry_run="$DRY_RUN"', run)
        self.assertEqual(self.dev["dev"]["steps"][0]["env"]["DRY_RUN"], "${{ needs.decide.outputs.dry_run }}")

    def test_a_dev_build_never_moves_daily_green_or_writes_the_nightly(self):
        text = yaml.safe_dump(self.dev)
        self.assertNotIn("daily-green", text)
        self.assertNotIn("git tag", text)
        self.assertNotIn("gh release", text)
        step = self.dev["dev"]["steps"][0]
        self.assertEqual(step["env"]["BRANCH"], "${{ needs.decide.outputs.branch }}")
        self.assertEqual(step["env"]["DEV_BRANCH"], "${{ needs.decide.outputs.dev_branch }}")
        run = step["run"]
        self.assertIn('[[ "${BRANCH:-}" == main || "${BRANCH:-}" == "$DEV_BRANCH" ]]', run)
        self.assertNotIn('${BRANCH:-main}', run)
        self.assertIn('gh workflow run nightly-build.yml --repo "$GITHUB_REPOSITORY" --ref "$ref" -f kind=dev', run)
        for name, job in self.dev.items():
            self.assertIn("inputs.kind == 'dev'", job["if"], name)
        self.assertIn("inputs.kind == 'nightly'", self.jobs["nightly"]["if"])

    @unittest.skipIf(os.name == "nt", "executes the POSIX dev dispatch step")
    def test_dev_dispatch_fails_closed_on_missing_or_unexpected_branch(self):
        script = self.dev["dev"]["steps"][0]["run"]
        with tempfile.TemporaryDirectory() as folder:
            bin_dir = Path(folder, "bin")
            bin_dir.mkdir()
            gh_stub = bin_dir / "gh"
            gh_stub.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$STUB_ARGS\"\n")
            gh_stub.chmod(0o755)
            git_stub = bin_dir / "git"
            git_stub.write_text("#!/bin/sh\nprintf '%s\\n' \"$STUB_REFS\"\n")
            git_stub.chmod(0o755)
            for branch, dev_branch, publish, refs, allowed in (
                ("", "dev/26.3", "false", "", False),
                ("topic", "dev/26.3", "false", "", False),
                ("main", "", "false", "", False),
                ("main", "dev/26.3", "false", "", True),
                ("dev/26.3", "dev/26.3", "false", "", True),
                ("main", "dev/26.4", "true", "", False),
                ("main", "dev/26.4", "true", f"{'b' * 40}\trefs/heads/dev/26.4", True),
            ):
                label = f"{branch or 'empty'}_{dev_branch or 'nodev'}_{publish}_{'present' if refs else 'absent'}"
                with self.subTest(case=label):
                    args_file = Path(folder, f"{label.replace('/', '_')}.args")
                    summary_file = Path(folder, f"{label.replace('/', '_')}.summary")
                    env = {
                        **os.environ,
                        "PATH": f"{bin_dir}:{os.environ['PATH']}",
                        "GITHUB_REPOSITORY": "sunrise-org/sunrise",
                        "GITHUB_STEP_SUMMARY": str(summary_file),
                        "HEAD_SHA": "a" * 40,
                        "BRANCH": branch,
                        "DEV_BRANCH": dev_branch,
                        "TAG": "dev-2026-12-20-aaaaaaa",
                        "DRY_RUN": "false" if publish == "true" else "true",
                        "PUBLISH": publish,
                        "STUB_REFS": refs,
                        "STUB_ARGS": str(args_file),
                    }
                    result = subprocess.run(["bash", "-e", "-c", script], cwd=ROOT, env=env,
                                            capture_output=True, text=True)
                    if allowed:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        argv = args_file.read_text().splitlines()
                        self.assertEqual(argv[argv.index("--ref") + 1], branch)
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(args_file.exists())

    def test_the_dev_build_starts_at_once_and_builds_its_own_sdk(self):
        # The SDK is built and published by `nightly build` itself, beside the game: nothing here waits for it.
        self.assertEqual(set(self.dev), {"dev"})
        self.assertEqual(self.dev["dev"]["needs"], "decide")

    def test_dev_builds_never_queue_with_nightlies_and_dry_runs_isolate(self):
        self.assertEqual(self.workflow["concurrency"]["queue"], "max")
        group = self.workflow["concurrency"]["group"]
        self.assertIn("format('{0}', inputs.dry_run) != 'false'", group)
        self.assertIn("startsWith(github.ref, 'refs/heads/dev/')", group)
        self.assertIn("startsWith(github.ref, 'refs/heads/nightly/')", group)
        self.assertIn("format('game-release-{0}-dry-run-{1}', inputs.kind, github.run_id)", group)
        self.assertIn("format('game-release-{0}-{1}', inputs.kind, github.ref)", group)
        for job_name, kind in (("dev", "dev"), ("nightly", "nightly")):
            self.assertEqual(self.jobs[job_name]["concurrency"]["queue"], "max", job_name)
            job_group = self.jobs[job_name]["concurrency"]["group"]
            self.assertIn(
                f"needs.decide.outputs.publish == 'true' && format('game-release-{kind}-dispatch-{{0}}', needs.decide.outputs.target)",
                job_group,
            )
            self.assertIn("format('game-release-dry-run-{0}', github.run_id)", job_group)

    def test_dev_branch_is_wired_through_ci_promote_and_prebuilt(self):
        dyna = load("dyna-ci.yml")
        self.assertEqual(dyna["on"]["push"]["branches"], ["main", "dev/*", "nightly/*", "release/*"])
        reuse = next(step for step in dyna["jobs"]["changes"]["steps"] if step.get("id") == "reuse")
        self.assertEqual(reuse["name"], "Reuse the merged head's passed gate")
        self.assertEqual(reuse["if"], "github.event_name == 'push' && github.ref == 'refs/heads/main'")
        promote = load("promote-dev.yml")
        self.assertEqual(list(promote["jobs"]), ["resolve", "promote", "book", "release-index"])
        resolve_run = promote["jobs"]["resolve"]["steps"][-1]["run"]
        self.assertIn("authorize \\\n", resolve_run)
        self.assertIn("--publish-kind dev --dry-run false --require-publish", resolve_run)
        self.assertIn("parse-release-tag", resolve_run)
        self.assertIn('git merge-base --is-ancestor "$sha" "refs/remotes/origin/$branch"', resolve_run)
        self.assertIn("assert_commit_version", resolve_run)
        self.assertEqual(promote["jobs"]["promote"]["needs"], "resolve")
        self.assertEqual(promote["jobs"]["book"]["needs"], ["resolve", "promote"])
        self.assertIn("needs.promote.outputs.sdk == 'true'", promote["jobs"]["book"]["if"])
        self.assertIn("github.ref == 'refs/heads/main'", promote["jobs"]["book"]["if"])
        prebuilt = load("prebuilt-game.yml")
        self.assertEqual(
            prebuilt["jobs"]["publish"]["with"]["publish"],
            "${{ github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/heads/dev/') || "
            "startsWith(github.ref, 'refs/heads/nightly/') || startsWith(github.ref, 'refs/heads/release/') }}",
        )

    def test_shared_release_write_locks_and_recovery_wal_refusal(self):
        sdk_pub = load("sdk-publish.yml")["jobs"]["publish"]["concurrency"]
        nightly_pub = load("nightly-build.yml")["jobs"]["publish"]["concurrency"]
        attach_sdk = load("macos-attach.yml")["jobs"]["attach-sdk"]["concurrency"]
        attach_game = load("macos-attach.yml")["jobs"]["attach-game"]["concurrency"]
        promote_conc = load("promote-dev.yml")["jobs"]["promote"]["concurrency"]
        for name, conc in (
            ("sdk-publish", sdk_pub),
            ("nightly-build", nightly_pub),
            ("attach-sdk", attach_sdk),
            ("attach-game", attach_game),
            ("promote-dev", promote_conc),
        ):
            self.assertEqual(conc["queue"], "max", name)
            self.assertEqual(conc["cancel-in-progress"], "false", name)
        self.assertEqual(sdk_pub["group"], "sdk-release-write-${{ inputs.commit }}")
        self.assertEqual(attach_sdk["group"], "sdk-release-write-${{ inputs.commit }}")
        self.assertEqual(promote_conc["group"], "sdk-release-write-${{ needs.resolve.outputs.sha }}")
        self.assertEqual(
            nightly_pub["group"],
            "${{ inputs.kind == 'nightly' && format('nightly-release-write-{0}', needs.pick.outputs.target) || "
            "inputs.kind == 'dev' && format('sdk-release-write-{0}', needs.pick.outputs.sha) || "
            "format('release-write-{0}', needs.pick.outputs.tag) }}",
        )
        self.assertEqual(
            attach_game["group"],
            "${{ inputs.kind == 'nightly' && format('nightly-release-write-{0}', needs.authorize.outputs.target) || "
            "inputs.kind == 'dev' && format('sdk-release-write-{0}', inputs.commit) || "
            "format('release-write-{0}', inputs.release_tag) }}",
        )
        promote_run = load("promote-dev.yml")["jobs"]["promote"]["steps"][-1]["run"]
        self.assertIn('check-no-recovery --id "$SDK_ID"', promote_run)
        self.assertIn('check-no-recovery --id "$GAME_ID"', promote_run)
        self.assertIn("sunrise-attach-recovery.json WAL asset detected", promote_run)
        sdk_release_run = load("sdk-publish.yml")["jobs"]["publish"]["steps"][7]["run"]
        self.assertLess(
            sdk_release_run.index('nightly.py check-no-recovery "$TAG"'),
            sdk_release_run.index('gh release delete "$TAG" --yes'),
        )
        dev_publish_run = next(
            s["run"] for s in load("nightly-build.yml")["jobs"]["publish"]["steps"]
            if s.get("name") == "Publish as the dev-<date>-<short> pre-release"
        )
        self.assertLess(
            dev_publish_run.index('nightly.py check-no-recovery "$TAG"'),
            dev_publish_run.index('gh release delete "$TAG" --yes'),
        )


class NightlyBuildDevTests(unittest.TestCase):
    def setUp(self):
        self.workflow = load("nightly-build.yml")
        self.steps = {step.get("name"): step for step in self.workflow["jobs"]["publish"]["steps"]}

    def test_a_dev_build_publishes_only_its_own_tag(self):
        nightly_step = self.steps["Publish as the `nightly` pre-release"]
        dev_step = self.steps["Publish as the dev-<date>-<short> pre-release"]
        self.assertIn("inputs.kind == 'nightly'", nightly_step["if"])
        self.assertIn("inputs.kind == 'dev'", dev_step["if"])
        self.assertIn("needs.pick.outputs.publish == 'true'", dev_step["if"])
        run = dev_step["run"]
        self.assertIn('gh release create "$TAG"', run)
        for never in ("rotate", "keep-source", "daily-green", "release create nightly", "prune --days", "release edit"):
            self.assertNotIn(never, run)
        self.assertIn('--title "$TITLE"', run)
        self.assertLess(run.index("require-sdk --draft"), run.index("gh release create"))

    def test_a_dev_build_is_a_draft_until_promoted_sdk_first(self):
        run = self.steps["Publish as the dev-<date>-<short> pre-release"]["run"]
        self.assertIn('gh release create "$TAG" --draft', run)
        self.assertNotIn("prune-dev", run)
        promote = load("promote-dev.yml")
        self.assertEqual(set(promote["on"]), {"workflow_dispatch"})
        public = promote["jobs"]["promote"]["steps"][-1]["run"]
        self.assertIn('sdk-index-match "$SHA" "$game/sdk.json" "$sdk/sdk.json"', public)
        self.assertIn('got_game != target', public)
        sdk_patch = public.index('gh api --method PATCH "repos/$GITHUB_REPOSITORY/releases/$SDK_ID"')
        game_patch = public.index('gh api --method PATCH "repos/$GITHUB_REPOSITORY/releases/$GAME_ID"')
        self.assertLess(public.index('verify-sums --tag "$SIGN_FOR" --publishing "$game"'), sdk_patch)
        self.assertLess(public.index('verify-sums --tag "$TAG" --signature SHA256SUMS.v2.sig --publishing "$game"'), sdk_patch)
        self.assertLess(public.index('sdk-index-match "$SHA" "$game/sdk.json" "$sdk/sdk.json"'), sdk_patch)
        self.assertLess(sdk_patch, game_patch)
        self.assertLess(game_patch, public.index('prune-dev --days 7 --target "$TARGET"'))

    @unittest.skipIf(os.name == "nt", "executes the POSIX promote step")
    def test_promote_dev_never_patches_sdk_or_game_when_verification_or_wal_fails(self):
        script = load("promote-dev.yml")["jobs"]["promote"]["steps"][-1]["run"]
        sha = "a" * 40
        tag = "dev-2026-12-20-aaaaaaa"
        cases = (
            ("game_sums_fail", "sums_fail", False, False, False, []),
            ("game_wal_file", "ok", True, False, False, []),
            ("sdk_wal_check", "ok", False, True, False, []),
            ("both_pass", "ok", False, False, True, ["PATCH:101", "PATCH:202"]),
        )
        for label, sums_mode, game_wal, sdk_wal_check, expect_ok, expect_patches in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                bin_dir = Path(tmp, "bin")
                bin_dir.mkdir()
                log = Path(tmp, "patches.log")
                out = Path(tmp, "out")
                summary = Path(tmp, "summary")
                runner_temp = Path(tmp, "runner")
                runner_temp.mkdir()
                (bin_dir / "gh").write_text(
                    "#!/bin/sh\n"
                    "if [ \"$1\" = api ] && [ \"$2\" = --method ] && [ \"$3\" = PATCH ]; then\n"
                    "  id=\"${4##*/}\"\n"
                    "  echo \"PATCH:$id\" >> \"$PATCH_LOG\"\n"
                    "  exit 0\n"
                    "fi\n"
                    "case \"$*\" in\n"
                    "  *releases/101*) printf '{\"id\":101,\"tag_name\":\"sdk-%s\",\"draft\":true,\"assets\":[]}\\n' \"$SHA\" ;;\n"
                    "  *releases/202*) printf '{\"id\":202,\"tag_name\":\"%s\",\"draft\":true,\"assets\":[]}\\n' \"$TAG\" ;;\n"
                    "  *) exit 1 ;;\n"
                    "esac\n"
                )
                (bin_dir / "gh").chmod(0o755)
                (bin_dir / "python3").write_text(
                    "#!/bin/sh\n"
                    "case \"$*\" in\n"
                    "  *check-no-recovery*) [ \"$FAIL_WAL_CHECK\" = 1 ] && exit 1 || exit 0 ;;\n"
                    "  *download-release-by-id*)\n"
                    "    dir=\"$4\"; mkdir -p \"$dir\"\n"
                    "    printf '{\"build\":{\"commit\":\"%s\",\"game\":\"26.3\"}}' \"$SHA\" > \"$dir/sdk.json\"\n"
                    "    if [ \"$5\" = --expect-tag ] && [ \"$6\" = \"$TAG\" ]; then\n"
                    "      printf '{\"version_id\":\"26.3\",\"build\":\"%s\",\"commit\":\"%s\",\"channel\":\"dev\"}' \"$TAG\" \"$SHA\" > \"$dir/sunrise-release.json\"\n"
                    "      [ \"$ADD_GAME_WAL\" = 1 ] && echo '{}' > \"$dir/sunrise-attach-recovery.json\"\n"
                    "    fi\n"
                    "    exit 0 ;;\n"
                    "  *verify-sums*)\n"
                    "    case \"$*\" in *\"--tag $TAG\"*|*\"--tag dev \"*) [ \"$SUMS_MODE\" = sums_fail ] && exit 1 ;; esac\n"
                    "    exit 0 ;;\n"
                    "  *sdk-index-match*|*prune-dev*|*\"- \"$SHA) exit 0 ;;\n"
                    "  *) exit 0 ;;\n"
                    "esac\n"
                )
                (bin_dir / "python3").chmod(0o755)
                env = {
                    **os.environ,
                    "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "GITHUB_REPOSITORY": "sunrise-org/sunrise",
                    "GITHUB_OUTPUT": str(out),
                    "GITHUB_STEP_SUMMARY": str(summary),
                    "RUNNER_TEMP": str(runner_temp),
                    "TAG": tag, "SHA": sha, "TARGET": "26.3", "SIGN_FOR": "dev", "ALSO_FOR": tag,
                    "GAME_ID": "202", "SDK_ID": "101", "RELEASES_PAUSED": "",
                    "PATCH_LOG": str(log),
                    "SUMS_MODE": sums_mode,
                    "ADD_GAME_WAL": "1" if game_wal else "0",
                    "FAIL_WAL_CHECK": "1" if sdk_wal_check else "0",
                }
                result = subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=tmp, env=env,
                                        capture_output=True, text=True)
                patches = log.read_text().splitlines() if log.exists() else []
                if expect_ok:
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                self.assertEqual(patches, expect_patches)

    def test_the_channel_signed_and_checked_is_the_kind(self):
        sign = self.workflow["jobs"]["sign"]["steps"][2]
        self.assertEqual(sign["env"]["KIND"], "${{ inputs.kind }}")
        self.assertEqual(sign["env"]["SIGN_FOR"], "${{ needs.pick.outputs.sign_for }}")
        self.assertEqual(sign["env"]["ALSO_FOR"], "${{ needs.pick.outputs.also_for }}")
        verify = self.steps["The signatures, checked as launchers check them"]["run"]
        self.assertIn('--tag "$SIGN_FOR" --publishing', verify)
        self.assertIn('--tag "$ALSO_FOR"', verify)
        self.assertIn('--signature SHA256SUMS.v2.sig --publishing', verify)
        self.assertEqual(self.workflow["on"]["workflow_dispatch"]["inputs"]["kind"]["default"], "nightly")

    def test_every_platform_leg_is_required(self):
        import json
        game = load("game-build.yml")
        build = game["jobs"]["build"]
        self.assertNotIn("kind", game["on"]["workflow_call"]["inputs"])
        rows = json.loads(game["jobs"]["plan"]["steps"][0]["env"]["ALL"])
        self.assertEqual({row["name"] for row in rows}, {"linux", "windows", "macos"})
        self.assertEqual(game["on"]["workflow_call"]["inputs"]["include_macos"]["default"], "true")
        self.assertNotIn("continue-on-error", build)
        self.assertEqual(game["jobs"]["linux-smoke"]["needs"], "legs")
        # A reusable workflow that ends failed or cancelled (an optional leg) passes back no outputs: signing and
        # publishing follow the legs job's build-complete marker, read by an ordinary job.
        self.assertNotIn("outputs", game["on"]["workflow_call"])
        marker = [step for step in game["jobs"]["legs"]["steps"] if step.get("with", {}).get("name") == "build-complete"]
        self.assertEqual([step["if"] for step in marker], ["steps.decide.outputs.complete == 'true'"])
        complete = self.workflow["jobs"]["complete"]
        self.assertEqual(complete["steps"][0]["with"]["name"], "build-complete")
        self.assertEqual(complete["outputs"]["complete"], "${{ steps.marker.outcome == 'success' }}")
        self.assertEqual(self.workflow["jobs"]["sign"]["needs"], ["pick", "build", "complete", "sdk-index"])
        self.assertEqual(self.workflow["jobs"]["publish"]["needs"],
                         ["pick", "build", "complete", "sign", "sdk-index"])
        for job in ("sign", "publish"):
            self.assertIn("needs.complete.outputs.complete == 'true'", self.workflow["jobs"][job]["if"])

    @unittest.skipIf(os.name == "nt", "executes the POSIX signing step")
    def test_a_build_without_its_mac_archive_is_never_signed(self):
        sign = self.workflow["jobs"]["sign"]["steps"][2]["run"]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "dist").mkdir()
            (root / "tools/ci").mkdir(parents=True)
            (root / "tools/ci/sign_release.sh").write_text(
                'for file in "${@:2}"; do test -f "$file" || exit 9; done\nprintf "%s\\n" "$@" > signed\n')
            for name in ("sunrise-linux-x86_64.tar.gz", "sunrise-windows-x64.zip",
                         "sunrise-server-linux-x86_64.tar.gz", "sunrise-source.tar.gz", "sunrise-release.json"):
                (root / "dist" / name).touch()
            for repository in ("sunrise-org/sunrise", "example/test"):
                result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", sign], cwd=root,
                                        env=dict(os.environ, KIND="dev", GITHUB_REPOSITORY=repository),
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            (root / "dist/sunrise-macos-arm64.zip").touch()
            subprocess.run(["bash", "-e", "-o", "pipefail", "-c", sign], cwd=root, check=True,
                           env=dict(os.environ, KIND="dev", GITHUB_REPOSITORY="sunrise-org/sunrise"))
            self.assertIn("dist/sunrise-macos-arm64.zip", (root / "signed").read_text().split())

    def test_the_sdk_builds_beside_the_game_and_is_published_before_the_game_is_signed(self):
        jobs = self.workflow["jobs"]
        # Both wait for the exporters' determinism check, and neither waits for the other.
        self.assertEqual(jobs["sdk"]["needs"], ["pick", "exporters"])
        self.assertEqual(jobs["build"]["needs"], ["pick", "exporters"])
        self.assertEqual(jobs["sdk"]["uses"], "./.github/workflows/prebuilt-game-build.yml")
        self.assertEqual(jobs["sdk"]["with"]["commit"], "${{ needs.pick.outputs.sha }}")
        self.assertEqual(jobs["sdk-publish"]["needs"], ["pick", "sdk"])
        self.assertEqual(jobs["sdk-publish"]["with"], {"commit": "${{ needs.pick.outputs.sha }}",
                                                       "publish": "${{ needs.pick.outputs.publish == 'true' }}",
                                                       "draft": "true",
                                                       "without_macos": "${{ vars.DECOUPLE_MACOS == 'on' }}"})
        self.assertIn("macos-attach.yml", jobs["dispatch-macos"]["steps"][0]["run"])
        self.assertEqual(jobs["sdk-index"]["needs"], ["pick", "sdk", "sdk-publish"])
        for name in ("sdk", "sdk-publish", "sdk-index"):
            self.assertIn("inputs.kind == 'dev'", jobs[name]["if"], name)
        # A Dev game is signed and published only with its SDK's index, so after sdk-<sha>.
        for name in ("sign", "publish"):
            self.assertIn("(inputs.kind != 'dev' || needs.sdk-index.result == 'success')", jobs[name]["if"], name)
        upload = jobs["sdk-index"]["steps"][-1]
        self.assertEqual(upload["with"]["name"], "sunrise-sdk-index")
        self.assertIn("nightly.py sdk-index", jobs["sdk-index"]["steps"][-2]["run"])
        # The index of the release sdk-publish left, never a write token to read a draft.
        self.assertNotIn("permissions", jobs["sdk-index"])
        self.assertIn("sdk-released-index", jobs["sdk-index"]["steps"][1]["with"]["name"])

    def test_dev_builds_never_replace_a_waiting_nightly(self):
        group = self.workflow["concurrency"]["group"]
        self.assertIn("format('nightly-build{0}-{1}'", group)
        self.assertIn("format('dev-build{0}-{1}'", group)
        self.assertIn("format('stable-build{0}-{1}'", group)


class DevToolsTests(unittest.TestCase):
    def test_old_dev_builds_go_but_the_newest_and_everything_else_stay(self):
        tags = [{"tagName": "dev-2026-11-01-aaaaaaa", "isPrerelease": True},
                {"tagName": "dev-2026-11-02-bbbbbbb", "isPrerelease": True},
                {"tagName": "dev-2026-11-12-ccccccc", "isPrerelease": True},
                {"tagName": "prebuilt-" + "d" * 40, "isPrerelease": True},
                {"tagName": "sdk-" + "d" * 40, "isPrerelease": True},
                {"tagName": "nightly-2026-11-01", "isPrerelease": True},
                {"tagName": "dev-2026-11-01", "isPrerelease": True},
                {"tagName": "dev-2026-11-01-eeeeeee", "isPrerelease": False}]
        today = dt.date(2026, 11, 13)
        self.assertEqual(nightly.stale_dev_builds(tags, today, 7),
                         ["dev-2026-11-01-aaaaaaa", "dev-2026-11-02-bbbbbbb"])
        # A long quiet spell: the newest stays however old.
        self.assertEqual(nightly.stale_dev_builds(tags[:2], dt.date(2027, 1, 1), 7), ["dev-2026-11-01-aaaaaaa"])
        # Drafts are neither pruned nor the newest: the newest public build stays beside a newer pending draft.
        drafts = [{"tagName": "dev-2026-10-01-fffffff", "isPrerelease": True, "isDraft": True},
                  {"tagName": "dev-2027-01-01-0000000", "isPrerelease": True, "isDraft": True}]
        self.assertEqual(nightly.stale_dev_builds(tags[:2] + drafts, dt.date(2027, 1, 2), 7), ["dev-2026-11-01-aaaaaaa"])

    def test_multiline_dev_tags_and_per_line_stale_dev_builds(self):
        sha = "0c02067" + "a" * 33
        date = "2026-11-15"
        with mock.patch.dict(os.environ, {"VERSIONED_26_3_TAGS": ""}):
            self.assertEqual(nightly.train.build_tag("dev", date, sha, target="26.3"), f"dev-{date}-0c02067")
            self.assertEqual(nightly.train.build_tag("dev", date, sha, target="26.4"), f"dev-26.4-{date}-0c02067")
            self.assertEqual(nightly.train.build_tag("dev", date, sha, target="26.4.1"), f"dev-26.4.1-{date}-0c02067")
        with mock.patch.dict(os.environ, {"VERSIONED_26_3_TAGS": "1"}):
            self.assertEqual(nightly.train.build_tag("dev", date, sha, target="26.3"), f"dev-26.3-{date}-0c02067")
        self.assertEqual(
            nightly.train.parse_release_tag("dev", f"dev-26.4-{date}-0c02067", target="26.4", commit=sha)["sign_for"],
            "dev-26.4",
        )
        self.assertEqual(
            nightly.train.parse_release_tag("dev", f"dev-26.4.1-{date}-0c02067", target="26.4.1", commit=sha)["sign_for"],
            "dev-26.4.1",
        )
        mixed = [
            {"tagName": "dev-2026-10-01-aaaaaaa", "isPrerelease": True},
            {"tagName": "dev-26.3-2026-10-02-bbbbbbb", "isPrerelease": True},
            {"tagName": "dev-26.4-2026-10-01-ccccccc", "isPrerelease": True},
            {"tagName": "dev-26.4-2026-10-03-ddddddd", "isPrerelease": True},
            {"tagName": "dev-26.4.1-2026-09-01-eeeeeee", "isPrerelease": True},
        ]
        # Each MC line keeps its own newest build independently.
        self.assertEqual(
            nightly.stale_dev_builds(mixed, dt.date(2026, 12, 1), 7),
            ["dev-2026-10-01-aaaaaaa", "dev-26.4-2026-10-01-ccccccc"],
        )
        self.assertEqual(
            nightly.stale_dev_builds(mixed, dt.date(2026, 12, 1), 7, target="26.4"),
            ["dev-26.4-2026-10-01-ccccccc"],
        )

    def test_pick_checks_the_gate_and_names_the_dev_build(self):
        sha = "0c02067" + "a" * 33
        # The SDK is built in the same run: the pick never asks for a published one.
        no_sdk = mock.patch.object(nightly, "sdk_ready", side_effect=AssertionError("the pick reads no SDK"))
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "out"
            back = os.getcwd()
            os.chdir(folder)
            try:
                env = {"GITHUB_REPOSITORY": "sunrise-org/sunrise", "GITHUB_OUTPUT": str(out), "NIGHTLY_BASE": sha,
                       "GITHUB_REF": "refs/heads/main"}
                with mock.patch.dict(os.environ, env), mock.patch.object(nightly, "git"), \
                        mock.patch.object(nightly.train, "channel_head", return_value=sha) as gate, \
                        no_sdk, mock.patch.object(nightly, "gh", return_value=""):
                    nightly.pick_dev()
                gate.assert_called_once_with("dev", sha, branch="main")
                values = dict(line.split("=", 1) for line in out.read_text().splitlines())
                today = dt.datetime.now(dt.timezone.utc).date().isoformat()
                self.assertEqual(values["tag"], f"dev-{today}-0c02067")
                self.assertEqual(values["version"], f"dev-{today}")
                self.assertEqual(values["sign_for"], "dev")
                self.assertEqual(values["also_for"], values["tag"])
                self.assertEqual(values["title"], f"Dev {today} · 0c02067")
                self.assertEqual(values["target"], "26.3")
                self.assertEqual(values["branch"], "main")
                self.assertEqual(values["source"], "main")
                self.assertEqual(values["build"], "true")
                notes = Path("nightly-notes.md").read_text()
                self.assertIn(f"sunrise-launcher install {values['tag']}", notes)
                self.assertIn(f"sunrise-release-sign verify --tag {values['tag']} --signature SHA256SUMS.v2.sig", notes)
                self.assertNotIn("sdk", values)
                # Published already (the same commit the same day): skipped, never replaced.
                skip_out = Path(folder) / "skip.out"
                with mock.patch.dict(os.environ, {**env, "GITHUB_OUTPUT": str(skip_out)}), \
                        mock.patch.object(nightly, "git"), \
                        mock.patch.object(nightly.train, "channel_head", return_value=sha), no_sdk, \
                        mock.patch.object(nightly, "gh", return_value='{"tagName": "x"}'):
                    nightly.pick_dev()
                skip_values = dict(line.split("=", 1) for line in skip_out.read_text().splitlines())
                self.assertEqual(skip_values["build"], "false")
                # On dev/26.3: fetches and verifies dev/26.3, and records it in outputs and notes.
                dev_out = Path(folder) / "dev.out"
                dev_env = {**env, "GITHUB_REF": "refs/heads/dev/26.3", "GITHUB_OUTPUT": str(dev_out)}
                with mock.patch.dict(os.environ, dev_env), mock.patch.object(nightly, "git") as git_mock, \
                        mock.patch.object(nightly.train, "channel_head", return_value=sha) as gate, \
                        no_sdk, mock.patch.object(nightly, "gh", return_value=""):
                    nightly.pick_dev()
                git_mock.assert_any_call(
                    "fetch", "--quiet", "origin", "+refs/heads/dev/26.3:refs/remotes/origin/dev/26.3"
                )
                gate.assert_called_once_with("dev", sha, branch="dev/26.3")
                dev_values = dict(line.split("=", 1) for line in dev_out.read_text().splitlines())
                self.assertEqual(dev_values["source"], "dev/26.3")
                self.assertEqual(dev_values["branch"], "dev/26.3")
                self.assertIn(f"dev/26.3 at {sha}", Path("nightly-notes.md").read_text())
            finally:
                os.chdir(back)


class ResumeRecoveryHardeningTests(unittest.TestCase):
    RELEASE_ID = 5001
    TAG = "dev-2026-12-20-0c02067"
    BUNDLE = {
        "SHA256SUMS": b"sums-v2",
        "SHA256SUMS.sig": b"sig-v2",
        "SHA256SUMS.v2.sig": b"v2-sig-v2",
        "sdk.json": b'{"sdk":"v2"}',
    }

    def _make_store(self, bundle_files, live_files):
        bundle_doc = {
            "version": 1,
            "release_id": self.RELEASE_ID,
            "tag": self.TAG,
            "files": {name: base64.b64encode(data).decode("ascii") for name, data in bundle_files.items()},
        }
        next_id = 100
        assets = {}
        uploaded = []
        deleted = []

        def put(name, data):
            nonlocal next_id
            next_id += 1
            assets[next_id] = (name, data)
            return next_id

        put(nightly.ATTACH_RECOVERY_ASSET, json.dumps(bundle_doc, sort_keys=True, separators=(",", ":")).encode())
        for name, data in live_files.items():
            put(name, data)

        def fake_gh(*args, check=True):
            if args[:3] == ("api", "-X", "DELETE"):
                asset_id = int(args[3].rsplit("/", 1)[1])
                name, _ = assets.pop(asset_id)
                deleted.append(name)
                return ""
            return json.dumps({
                "id": self.RELEASE_ID,
                "tag_name": self.TAG,
                "draft": True,
                "assets": [
                    {"id": aid, "name": name, "size": len(data),
                     "digest": f"sha256:{hashlib.sha256(data).hexdigest()}"}
                    for aid, (name, data) in assets.items()
                ],
            })

        def fake_download(repo, asset_id):
            return assets[asset_id][1]

        def fake_upload(url, path, token):
            name = url.split("name=", 1)[1].split("&", 1)[0]
            data = Path(path).read_bytes()
            uploaded.append(name)
            return {"id": put(name, data), "name": name}

        return assets, uploaded, deleted, fake_gh, fake_download, fake_upload

    def _run_resume(self, store, files):
        _, _, _, fake_gh, fake_download, fake_upload = store
        with mock.patch.dict(os.environ, {"GH_TOKEN": "tok", "RELEASES_PAUSED": "0"}), \
                mock.patch.object(nightly, "gh", side_effect=fake_gh), \
                mock.patch.object(nightly, "_download_asset_bytes", side_effect=fake_download), \
                mock.patch.object(nightly, "_upload_asset", side_effect=fake_upload):
            nightly.upload_release_by_id(self.RELEASE_ID, files, expect_tag=self.TAG, resume_recovery=True)

    def test_partial_subset_fails_and_keeps_wal_when_other_bundle_files_missing_or_stale(self):
        for omitted in ("SHA256SUMS.sig", "SHA256SUMS.v2.sig", "sdk.json"):
            for state in ("missing", "stale"):
                with self.subTest(omitted=omitted, state=state), tempfile.TemporaryDirectory() as tmp:
                    live = dict(self.BUNDLE)
                    if state == "missing":
                        live.pop(omitted)
                    else:
                        live[omitted] = b"stale-bytes"
                    store = self._make_store(self.BUNDLE, live)
                    sums = Path(tmp, "SHA256SUMS")
                    sums.write_bytes(self.BUNDLE["SHA256SUMS"])
                    with self.assertRaisesRegex(SystemExit, f"keeping {nightly.ATTACH_RECOVERY_ASSET}"):
                        self._run_resume(store, [sums])
                    assets, _, deleted, _, _, _ = store
                    self.assertIn(nightly.ATTACH_RECOVERY_ASSET, {name for name, _ in assets.values()})
                    self.assertNotIn(nightly.ATTACH_RECOVERY_ASSET, deleted)

    def test_mismatched_bytes_or_unexpected_file_fails_before_any_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Mismatched local bytes
            store = self._make_store(self.BUNDLE, dict(self.BUNDLE))
            before = dict(store[0])
            bad_sums = Path(tmp, "SHA256SUMS")
            bad_sums.write_bytes(b"tampered")
            with self.assertRaisesRegex(SystemExit, "bytes do not match"):
                self._run_resume(store, [bad_sums])
            self.assertEqual(store[0], before)
            self.assertEqual(store[1], [])
            self.assertEqual(store[2], [])

            # Unexpected metadata file absent from a valid SDK recovery bundle (which requires no v2 sig)
            sdk_tag = "sdk-" + "a" * 40
            sdk_bundle = {k: v for k, v in self.BUNDLE.items() if k != "SHA256SUMS.v2.sig"}
            bundle_doc = {
                "version": 1,
                "release_id": self.RELEASE_ID,
                "tag": sdk_tag,
                "files": {name: base64.b64encode(data).decode("ascii") for name, data in sdk_bundle.items()},
            }
            store2 = self._make_store(sdk_bundle, dict(sdk_bundle))
            assets2, uploaded2, deleted2, fake_gh2, fake_dl2, fake_ul2 = store2
            wal_id = next(aid for aid, (name, _) in assets2.items() if name == nightly.ATTACH_RECOVERY_ASSET)
            assets2[wal_id] = (nightly.ATTACH_RECOVERY_ASSET, json.dumps(bundle_doc, sort_keys=True, separators=(",", ":")).encode())

            def sdk_gh(*args, check=True):
                if args[:3] == ("api", "-X", "DELETE"):
                    return fake_gh2(*args, check=check)
                data = json.loads(fake_gh2(*args, check=check))
                data["tag_name"] = sdk_tag
                return json.dumps(data)

            before2 = dict(assets2)
            extra = Path(tmp, "SHA256SUMS.v2.sig")
            extra.write_bytes(self.BUNDLE["SHA256SUMS.v2.sig"])
            with mock.patch.dict(os.environ, {"GH_TOKEN": "tok", "RELEASES_PAUSED": "0"}), \
                    mock.patch.object(nightly, "gh", side_effect=sdk_gh), \
                    mock.patch.object(nightly, "_download_asset_bytes", side_effect=fake_dl2), \
                    mock.patch.object(nightly, "_upload_asset", side_effect=fake_ul2):
                with self.assertRaisesRegex(SystemExit, "is not in sunrise-attach-recovery.json"):
                    nightly.upload_release_by_id(self.RELEASE_ID, [extra], expect_tag=sdk_tag, resume_recovery=True)
            self.assertEqual(assets2, before2)
            self.assertEqual(uploaded2, [])
            self.assertEqual(deleted2, [])

    def test_matching_partial_subset_and_full_set_verify_and_delete_wal(self):
        for names in (("SHA256SUMS",), tuple(self.BUNDLE)):
            with self.subTest(names=names), tempfile.TemporaryDirectory() as tmp:
                store = self._make_store(self.BUNDLE, dict(self.BUNDLE))
                files = []
                for name in names:
                    path = Path(tmp, name)
                    path.write_bytes(self.BUNDLE[name])
                    files.append(path)
                self._run_resume(store, files)
                assets, _, deleted, _, _, _ = store
                self.assertNotIn(nightly.ATTACH_RECOVERY_ASSET, {name for name, _ in assets.values()})
                self.assertEqual(deleted[-1], nightly.ATTACH_RECOVERY_ASSET)
                for name, data in self.BUNDLE.items():
                    self.assertIn((name, data), assets.values())

    def test_empty_bundle_entry_is_rejected_and_keeps_wal(self):
        bundle_with_empty = {**self.BUNDLE, "SHA256SUMS.sig": b""}
        store = self._make_store(bundle_with_empty, dict(self.BUNDLE))
        before = dict(store[0])
        with self.assertRaisesRegex(SystemExit, "must not be empty"):
            self._run_resume(store, [])
        self.assertEqual(store[0], before)
        self.assertEqual(store[1], [])
        self.assertEqual(store[2], [])

    def test_game_release_bundle_missing_v2_sig_is_rejected_and_keeps_wal(self):
        without_v2 = {k: v for k, v in self.BUNDLE.items() if k != "SHA256SUMS.v2.sig"}
        store = self._make_store(without_v2, dict(without_v2))
        before = dict(store[0])
        with self.assertRaisesRegex(SystemExit, "missing required files: SHA256SUMS.v2.sig"):
            self._run_resume(store, [])
        self.assertEqual(store[0], before)

    def test_game_release_bundle_missing_sdk_json_is_rejected_and_keeps_wal(self):
        without_sdk = {k: v for k, v in self.BUNDLE.items() if k != "sdk.json"}
        store = self._make_store(without_sdk, dict(without_sdk))
        before = dict(store[0])
        with self.assertRaisesRegex(SystemExit, "missing required files: sdk.json"):
            self._run_resume(store, [])
        self.assertEqual(store[0], before)
        self.assertEqual(store[1], [])
        self.assertEqual(store[2], [])

    def test_resume_without_expect_tag_pins_initial_tag_and_keeps_wal_on_move(self):
        store = self._make_store(self.BUNDLE, dict(self.BUNDLE))
        assets, uploaded, deleted, fake_gh, fake_download, fake_upload = store
        calls = 0

        def moving_gh(*args, check=True):
            nonlocal calls
            if args[:3] == ("api", "-X", "DELETE"):
                return fake_gh(*args, check=check)
            calls += 1
            data = json.loads(fake_gh(*args, check=check))
            if calls >= 2:
                data["tag_name"] = "nightly-2026-12-20"
            return json.dumps(data)

        with mock.patch.dict(os.environ, {"GH_TOKEN": "tok", "RELEASES_PAUSED": "0"}), \
                mock.patch.object(nightly, "gh", side_effect=moving_gh), \
                mock.patch.object(nightly, "_download_asset_bytes", side_effect=fake_download), \
                mock.patch.object(nightly, "_upload_asset", side_effect=fake_upload):
            with self.assertRaisesRegex(SystemExit, f"keeping {nightly.ATTACH_RECOVERY_ASSET}"):
                nightly.upload_release_by_id(self.RELEASE_ID, [], expect_tag=None, resume_recovery=True)
        self.assertEqual(uploaded, [])
        self.assertEqual(deleted, [])
        self.assertIn(nightly.ATTACH_RECOVERY_ASSET, {name for name, _ in assets.values()})


class RecoveryWalGuardTests(unittest.TestCase):
    SHA = "b" * 40
    TAG = f"sdk-{SHA}"

    def test_require_no_recovery_wal_rejects_public_and_draft_and_allows_clean_or_404(self):
        wal_asset = {"name": nightly.ATTACH_RECOVERY_ASSET}
        # By ID: WAL rejected, clean and 404 allowed.
        with mock.patch.object(nightly, "gh", return_value=json.dumps({"assets": [wal_asset]})):
            with self.assertRaisesRegex(SystemExit, nightly.ATTACH_RECOVERY_ASSET):
                nightly.require_no_recovery_wal(release_id=123)
        with mock.patch.object(nightly, "gh", return_value=json.dumps({"assets": [{"name": "sdk.json"}]})):
            nightly.require_no_recovery_wal(release_id=123)
        with mock.patch.object(nightly, "gh", side_effect=SystemExit("gh api: HTTP 404 Not Found")):
            nightly.require_no_recovery_wal(release_id=123)

        # By tag: public WAL rejected.
        with mock.patch.object(nightly, "gh", return_value=json.dumps({"assets": [wal_asset]})):
            with self.assertRaisesRegex(SystemExit, nightly.ATTACH_RECOVERY_ASSET):
                nightly.require_no_recovery_wal(self.TAG)

        # By tag: tag endpoint 404 falls through to paginated list and rejects draft carrying WAL.
        def draft_gh(*args, check=True):
            if "/releases/tags/" in args[-1]:
                raise SystemExit("gh api: HTTP 404 Not Found")
            return json.dumps([{"tag_name": self.TAG, "draft": True, "assets": [wal_asset]}])

        with mock.patch.object(nightly, "gh", side_effect=draft_gh):
            with self.assertRaisesRegex(SystemExit, nightly.ATTACH_RECOVERY_ASSET):
                nightly.require_no_recovery_wal(self.TAG)

        # By tag: absent on both tag and list endpoints passes.
        def missing_gh(*args, check=True):
            if "/releases/tags/" in args[-1]:
                raise SystemExit("gh api: HTTP 404 Not Found")
            return json.dumps([])

        with mock.patch.object(nightly, "gh", side_effect=missing_gh):
            nightly.require_no_recovery_wal(self.TAG)

    def test_ready_sdk_shas_published_index_and_require_sdk_reject_recovery_wal(self):
        complete_assets = [{"name": name} for name in nightly.SDK_ASSETS]
        wal_assets = complete_assets + [{"name": nightly.ATTACH_RECOVERY_ASSET}]
        clean_sha = "c" * 40
        pages = [[
            {"tag_name": f"sdk-{self.SHA}", "draft": False, "assets": wal_assets},
            {"tag_name": f"sdk-{clean_sha}", "draft": False, "assets": complete_assets},
        ]]
        with mock.patch.object(nightly.train, "gh_json", return_value=pages):
            self.assertEqual(nightly.ready_sdk_shas(), {clean_sha})
        with mock.patch.object(nightly, "gh", return_value=json.dumps({"assets": [{"name": nightly.ATTACH_RECOVERY_ASSET}]})):
            with self.assertRaisesRegex(SystemExit, nightly.ATTACH_RECOVERY_ASSET):
                nightly.published_index(self.SHA)
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "sunrise-org/sunrise"}), \
                mock.patch.object(nightly.train, "gh_json", return_value=pages):
            with self.assertRaisesRegex(SystemExit, f"no complete sdk-{self.SHA} release"):
                nightly.require_sdk(self.SHA)

    def test_rotate_refuses_rolling_or_same_day_dated_release_with_recovery_wal(self):
        wal_asset = {"name": nightly.ATTACH_RECOVERY_ASSET}
        # Rolling release carries WAL -> zero edit/delete calls.
        calls = []
        def rolling_gh(*args, check=True):
            calls.append(args)
            return json.dumps({"name": "Nightly 2026-12-20 · aaaaaaa", "assets": [wal_asset]})
        with mock.patch.dict(os.environ, {"RELEASES_PAUSED": "", "FORCE": ""}), \
                mock.patch.object(nightly, "gh", side_effect=rolling_gh):
            with self.assertRaisesRegex(SystemExit, nightly.ATTACH_RECOVERY_ASSET):
                nightly.rotate(tag="nightly")
        self.assertFalse(any(c[:2] in (("release", "edit"), ("release", "delete")) for c in calls))

        # Same-day dated release carries WAL -> zero edit/delete calls.
        dated_calls = []
        def dated_gh(*args, check=True):
            dated_calls.append(args)
            if args[:3] == ("release", "view", "nightly-26.4"):
                return json.dumps({"name": "Nightly 26.4 2026-12-20 · aaaaaaa", "assets": []})
            if args[:3] == ("release", "view", "nightly-26.4-2026-12-20"):
                return json.dumps({"tagName": "nightly-26.4-2026-12-20", "assets": [wal_asset]})
            raise AssertionError(f"unexpected gh call: {args}")
        with mock.patch.dict(os.environ, {"RELEASES_PAUSED": "", "FORCE": ""}), \
                mock.patch.object(nightly, "gh", side_effect=dated_gh):
            with self.assertRaisesRegex(SystemExit, nightly.ATTACH_RECOVERY_ASSET):
                nightly.rotate(tag="nightly-26.4")
        self.assertFalse(any(c[:2] in (("release", "edit"), ("release", "delete")) for c in dated_calls))

    def test_prune_and_prune_dev_skip_recovery_wal_and_api_errors(self):
        wal_asset = {"name": nightly.ATTACH_RECOVERY_ASSET}
        cases = (
            (
                "prune_dev",
                lambda: nightly.prune_dev(7, target="26.4"),
                [
                    {"tagName": "dev-26.4-2026-01-01-aaaaaaa", "isPrerelease": True, "isDraft": False},
                    {"tagName": "dev-26.4-2026-01-02-bbbbbbb", "isPrerelease": True, "isDraft": False},
                    {"tagName": "dev-26.4-2026-01-03-ccccccc", "isPrerelease": True, "isDraft": False},
                    {"tagName": "dev-26.4-2026-01-04-ddddddd", "isPrerelease": True, "isDraft": False},
                ],
                "dev-26.4-2026-01-01-aaaaaaa",
                "dev-26.4-2026-01-02-bbbbbbb",
                "dev-26.4-2026-01-03-ccccccc",
            ),
            (
                "prune",
                lambda: nightly.prune(7, tag="nightly-26.4"),
                [
                    {"tagName": "nightly-26.4-2026-01-01", "isPrerelease": True},
                    {"tagName": "nightly-26.4-2026-01-02", "isPrerelease": True},
                    {"tagName": "nightly-26.4-2026-01-03", "isPrerelease": True},
                ],
                "nightly-26.4-2026-01-01",
                "nightly-26.4-2026-01-02",
                "nightly-26.4-2026-01-03",
            ),
        )
        for name, run_prune, listing, wal_tag, clean_tag, error_tag in cases:
            with self.subTest(fn=name):
                deleted = []

                def fake_gh(*args, check=True):
                    if args[:2] == ("release", "list"):
                        return json.dumps(listing)
                    if args[:2] == ("release", "delete"):
                        deleted.append(args[2])
                        return ""
                    if args[0] == "api" and "/releases/tags/" in args[-1]:
                        tag = args[-1].rsplit("/", 1)[1]
                        if tag == wal_tag:
                            return json.dumps({"assets": [wal_asset]})
                        if tag == clean_tag:
                            return json.dumps({"assets": [{"name": "sunrise-release.json"}]})
                        if tag == error_tag:
                            raise SystemExit("gh api: HTTP 500 Internal Server Error")
                    raise AssertionError(f"unexpected gh call: {args}")

                with mock.patch.object(nightly, "gh", side_effect=fake_gh):
                    run_prune()
                self.assertEqual(deleted, [clean_tag])


if __name__ == "__main__":
    unittest.main()
