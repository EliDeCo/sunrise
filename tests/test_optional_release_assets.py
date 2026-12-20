"""Execute release shell steps with every archive present, and with one missing."""

import base64
import hashlib
from itertools import product
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from tests.os_support import BASH, POSIX_BASH

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = {
    "sunrise-linux-x86_64.tar.gz", "sunrise-windows-x64.zip", "sunrise-macos-arm64.zip",
    "sunrise-server-linux-x86_64.tar.gz", "sunrise-source.tar.gz", "sunrise-release.json",
}


def run_step(containing):
    workflow = (ROOT / ".github/workflows/nightly-build.yml").read_text()
    for match in re.finditer(r"^        run: \|\n((?:          .*\n|\n)+)", workflow, re.MULTILINE):
        script = "\n".join(line[10:] for line in match[1].splitlines())
        if containing in script:
            return script
    raise AssertionError(f"no workflow step containing {containing}")


@unittest.skipUnless(POSIX_BASH and shutil.which("openssl") and shutil.which("sha256sum"),
                     "release shell checks require a bash that is not WSL's, OpenSSL and sha256sum")
class OptionalReleaseAssetsTests(unittest.TestCase):
    def test_sign_and_publish_need_every_platform(self):
        lines = (
            ("nightly", "nightly-2026-11-04-0123456", "Nightly 2026-11-04 · 0123456", "26.3"),
            ("nightly-26.4", "nightly-26.4-2026-11-04-0123456", "Nightly 26.4 2026-11-04 · 0123456", "26.4"),
        )
        for repository, (tag, also_for, title, target), missing in product(
            ("sunrise-org/sunrise", "horizon-rust/horizon"),
            lines,
            (None, "sunrise-macos-arm64.zip"),
        ):
            with self.subTest(repository=repository, tag=tag, missing=missing), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                dist = root / "dist"
                dist.mkdir()
                present = REQUIRED - {missing}
                # The fork's Nightly carries its SDK's index in its signed sums; upstream's has no SDK.
                if repository == "sunrise-org/sunrise":
                    present |= {"sdk.json"}
                for name in present:
                    (dist / name).write_text(name)
                script_dir = root / "tools/ci"
                script_dir.mkdir(parents=True)
                shutil.copy(ROOT / "tools/ci/sign_release.sh", script_dir)
                # SHORT is the commit the title and SHA256SUMS.v2.sig (ALSO_FOR) name.
                env = dict(os.environ, GITHUB_REPOSITORY=repository, EPHEMERAL="yes", SHA="0123456789abcdef",
                           SHORT="0123456", DATE="2026-11-04", KIND="nightly", TAG=tag, SIGN_FOR=tag,
                           ALSO_FOR=also_for, TITLE=title, TARGET=target, SOURCE_TAG="nightly-test",
                           RELEASE_SIGNING_KEY="", RELEASE_SIGNING_KEY_NEXT="")
                signed = subprocess.run([BASH, "-e", "-c", run_step('sign_release.sh "$SIGN_FOR"')],
                                        cwd=root, env=env, text=True, capture_output=True)
                if missing:
                    self.assertNotEqual(signed.returncode, 0)
                    continue
                self.assertEqual(signed.returncode, 0, signed.stderr)
                # Windows' sha256sum defaults to binary mode, marked by a * before each name.
                sums = {name.removeprefix("*"): digest for digest, name in
                        (line.split() for line in (dist / "SHA256SUMS").read_text().splitlines())}
                self.assertEqual(sums, {name: hashlib.sha256(name.encode()).hexdigest() for name in present})
                self.assertTrue((dist / "SHA256SUMS.sig").stat().st_size)
                self.assertTrue((dist / "SHA256SUMS.v2.sig").stat().st_size)
                (dist / "smoke-test.json").write_text("{}")
                (dist / "nightly-notes.md").write_text("test")
                # Isolate GitHub and tag rotation while recording exact CLI arguments.
                stubs = '''
python3() { printf '%s\\n' "$*" >> py-calls; }
gh() {
  printf '%s\\n' "$@" > gh-args
  for arg in "$@"; do
    case "$arg" in dist/*)
      file=${arg%%#*}
      test -f "$file" || return 1
      printf '%s\\n' "$file" >> published
    esac
  done
}
'''
                published = subprocess.run(
                    [BASH, "-e", "-c", stubs + run_step('gh release create "$TAG" --prerelease --latest=false')],
                    cwd=root, env=env, text=True, capture_output=True)
                self.assertEqual(published.returncode, 0, published.stderr)
                args = (root / "gh-args").read_text().splitlines()
                self.assertEqual(args[:3], ["release", "create", tag])
                self.assertEqual(args[args.index("--title") + 1], title)
                py_calls = (root / "py-calls").read_text().splitlines()
                self.assertIn(f"tools/ci/nightly.py rotate --tag {tag}", py_calls)
                self.assertIn(f"tools/ci/nightly.py prune --days 7 --tag {tag}", py_calls)
                self.assertIn(f"tools/ci/nightly.py prune-builds --days 7 --target {target}", py_calls)
                files = {Path(name).name for name in (root / "published").read_text().splitlines()}
                self.assertEqual(files, present | {"SHA256SUMS", "SHA256SUMS.sig", "SHA256SUMS.v2.sig", "smoke-test.json",
                                                   "nightly-notes.md"})

    def test_a_stable_release_has_a_nightlys_assets_both_signed_for_its_tag(self):
        # A launcher checks a stable release as signed_digest does: SHA256SUMS signed for "horizon release <tag>".
        for tag in ("26.3-0.1.0", "26.4-0.1.0"):
            with self.subTest(tag=tag), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                dist = root / "dist"
                dist.mkdir()
                present = REQUIRED | {"sdk.json"}
                for name in present:
                    (dist / name).write_text(name)
                (root / "tools/ci").mkdir(parents=True)
                shutil.copy(ROOT / "tools/ci/sign_release.sh", root / "tools/ci")
                env = dict(os.environ, GITHUB_REPOSITORY="sunrise-org/sunrise", EPHEMERAL="yes", SHA="0123456789abcdef",
                           SHORT="0123456", DATE="2026-11-20", KIND="stable", SIGN_FOR=tag, ALSO_FOR=tag, TAG=tag,
                           RELEASE_SIGNING_KEY="", RELEASE_SIGNING_KEY_NEXT="")
                signed = subprocess.run([BASH, "-e", "-c", run_step('sign_release.sh "$SIGN_FOR"')],
                                        cwd=root, env=env, text=True, capture_output=True)
                self.assertEqual(signed.returncode, 0, signed.stderr)
                message = root / "message"
                message.write_bytes(f"horizon release {tag}\n".encode() + (dist / "SHA256SUMS").read_bytes())
                # ephemeral.pub is the raw 32-byte key; OpenSSL takes it as DER SubjectPublicKeyInfo.
                spki = bytes.fromhex("302a300506032b6570032100") + base64.b64decode((dist / "ephemeral.pub").read_text())
                (root / "key.der").write_bytes(spki)
                for name in ("SHA256SUMS.sig", "SHA256SUMS.v2.sig"):
                    lines = (dist / name).read_text().split()
                    self.assertEqual(len(lines), 1, name)
                    (root / "sig").write_bytes(base64.b64decode(lines[0]))
                    checked = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(root / "key.der"),
                                              "-keyform", "DER", "-rawin", "-in", str(message), "-sigfile", str(root / "sig")],
                                             capture_output=True, text=True)
                    self.assertEqual(checked.returncode, 0, f"{name}: {checked.stdout}{checked.stderr}")
                # Never signed for another tag beside its own.
                other_tag = tag.rsplit(".", 1)[0] + ".1"
                other = subprocess.run([BASH, "-e", "-c", run_step('sign_release.sh "$SIGN_FOR"')], cwd=root,
                                       env=dict(env, ALSO_FOR=other_tag), text=True, capture_output=True)
                self.assertNotEqual(other.returncode, 0)
                self.assertIn("nor a stable tag's own", other.stderr)
                (dist / "smoke-test.json").write_text("{}")
                (dist / "nightly-notes.md").write_text("test")
                subprocess.run([BASH, "-e", "-c", run_step('sign_release.sh "$SIGN_FOR"')], cwd=root, env=env, check=True,
                               capture_output=True)
                stubs = """
python3() { :; }
gh() {
  printf '%s\\n' "$*" >> command
  for arg in "$@"; do
    case "$arg" in dist/*) test -f "${arg%%#*}" || return 1; printf '%s\\n' "${arg%%#*}" >> published; esac
  done
}
"""
                published = subprocess.run([BASH, "-e", "-c", stubs + run_step('gh release create "$TAG" --verify-tag --latest=false')],
                                           cwd=root, env=env, text=True, capture_output=True)
                self.assertEqual(published.returncode, 0, published.stderr)
                files = {Path(name).name for name in (root / "published").read_text().splitlines()}
                self.assertEqual(files, present | {"SHA256SUMS", "SHA256SUMS.sig", "SHA256SUMS.v2.sig", "smoke-test.json",
                                                   "nightly-notes.md"}, "the Nightly's asset set")
                command = (root / "command").read_text()
                self.assertIn(f"release create {tag} --verify-tag --latest=false", command)
                self.assertNotIn("--target", command)
                self.assertNotIn("--prerelease", command)

    def test_a_dev_build_is_signed_for_its_channel_and_published_under_its_own_tag(self):
        cases = (
            ("dev", "dev-2026-11-13-0123456", "Dev 2026-11-13 · 0123456", "26.3", ("nightly", "nightly-26.4", "dev-26.4")),
            ("dev-26.4", "dev-26.4-2026-11-13-0123456", "Dev 26.4 2026-11-13 · 0123456", "26.4", ("nightly-26.4", "nightly", "dev")),
        )
        for sign_for, tag, title, target, refused_channels in cases:
            with self.subTest(sign_for=sign_for, tag=tag), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                dist = root / "dist"
                dist.mkdir()
                present = REQUIRED
                for name in present:
                    (dist / name).write_text(name)
                (root / "tools/ci").mkdir(parents=True)
                shutil.copy(ROOT / "tools/ci/sign_release.sh", root / "tools/ci")
                env = dict(os.environ, GITHUB_REPOSITORY="horizon-rust/horizon", EPHEMERAL="yes", SHA="0123456789abcdef",
                           SHORT="0123456", DATE="2026-11-13", KIND="dev", SIGN_FOR=sign_for, ALSO_FOR=tag,
                           TAG=tag, TITLE=title, TARGET=target, RELEASE_SIGNING_KEY="", RELEASE_SIGNING_KEY_NEXT="")
                signed = subprocess.run([BASH, "-e", "-c", run_step('sign_release.sh "$SIGN_FOR"')],
                                        cwd=root, env=env, text=True, capture_output=True)
                self.assertEqual(signed.returncode, 0, signed.stderr)
                (dist / "smoke-test.json").write_text("{}")
                (dist / "nightly-notes.md").write_text("test")
                stubs = """
python3() { :; }
gh() {
  if [[ "$1 $2" == "release view" ]]; then return 1; fi
  printf '%s\\n' "$@" > gh-args
  for arg in "$@"; do case "$arg" in dist/*) test -f "$arg" || return 1; esac; done
}
"""
                published = subprocess.run(
                    [BASH, "-e", "-c", stubs + run_step('gh release create "$TAG" --draft --prerelease --latest=false')],
                    cwd=root, env=dict(env, GITHUB_STEP_SUMMARY=str(root / "summary")),
                    text=True, capture_output=True)
                self.assertEqual(published.returncode, 0, published.stderr)
                args = (root / "gh-args").read_text().splitlines()
                self.assertEqual(args[:3], ["release", "create", tag])
                self.assertEqual(args[args.index("--title") + 1], title)
                self.assertIn("--prerelease", args)
                self.assertIn("--draft", args)
                for wrong in refused_channels:
                    self.assertNotIn(wrong, args)
                files = {Path(arg).name for arg in args if arg.startswith("dist/")}
                self.assertEqual(files, present | {"SHA256SUMS", "SHA256SUMS.sig", "SHA256SUMS.v2.sig", "smoke-test.json",
                                                   "nightly-notes.md"})
                # A Dev build's version signed beside another channel or line is refused before anything is signed.
                for wrong in refused_channels:
                    kind = "nightly" if wrong.startswith("nightly") else "dev"
                    refused = subprocess.run([BASH, "-e", "-c", run_step('sign_release.sh "$SIGN_FOR"')], cwd=root,
                                             env=dict(env, KIND=kind, SIGN_FOR=wrong), text=True, capture_output=True)
                    self.assertNotEqual(refused.returncode, 0, f"expected refusal for {tag} with SIGN_FOR={wrong}")
