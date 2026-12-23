import base64
import contextlib
import copy
import datetime as dt
import hashlib
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from tests.os_support import needs_ed25519_openssl, needs_pass_fds
from tests.test_ci_concurrency import ROOT, concurrency_for
from tests.test_release_job_graph import Expression, condition, needs_of, truthy
from tools import release_train as train
from tools.ci import nightly, release_index, vendored_yaml

yaml = vendored_yaml.load()

# TEST-ONLY keys: public seeds, in no release-keys.txt.
PKCS8 = bytes.fromhex("302e020100300506032b657004220420")
KEY = PKCS8 + b"SUNRISE-TEST-ONLY-ED25519-SEED-1"
PUBLIC = "Y+BMn/yBRxa189nrN89tOG/VIDZao6Fp2UFIsn+qNaQ="
NEXT_KEY = PKCS8 + b"SUNRISE-TEST-ONLY-ED25519-SEED-2"
NOW = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
SERIAL = int(NOW.timestamp())
LINUX = "sunrise-linux-x86_64.tar.gz"
MACOS = "sunrise-macos-arm64.zip"
GAME_FILES = (LINUX, "sunrise-windows-x64.zip", "sunrise-windows-arm64.zip", "sunrise-linux-musl-x86_64.tar.gz",
              MACOS, "sunrise-macos-x64.zip", "sunrise-server-linux-x86_64.tar.gz", "sunrise-source.tar.gz")
SDK_TARGETS = ("x86_64-unknown-linux-gnu", "x86_64-unknown-linux-gnu-server", "x86_64-pc-windows-gnu",
               "aarch64-apple-darwin")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def commit_of(number):
    return f"{number:07x}{'0' * 33}"


def signature(message, key=KEY):
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        (work / "message").write_bytes(message)
        (work / "key").write_bytes(key)
        made = subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", "key", "-keyform", "DER", "-in",
                               "message"], cwd=work, check=True, capture_output=True).stdout
    return base64.b64encode(made).decode() + "\n"


def at(day, hour=2):
    return f"{day}T{hour:02}:00:00Z"


class Hub:
    """GitHub's releases in memory: the listing, the public downloads, and the live release-index' API."""

    def __init__(self):
        self.repositories = {release_index.REPOSITORY: [], release_index.LAUNCHER_REPOSITORY: []}
        self.downloads, self.steps, self.assets = [], 0, 0
        self.fail_from, self.fail_applies, self.fails_once = None, False, False

    def list(self, repository):
        return copy.deepcopy([{**r, "assets": [{k: v for k, v in a.items() if k != "data"} for a in r["assets"]]}
                              for r in self.repositories[repository]])

    def release(self, tag, repository=release_index.REPOSITORY):
        return next((r for r in self.repositories[repository] if r["tag_name"] == tag), None)

    def asset(self, name, data):
        self.assets += 1
        return {"id": self.assets, "name": name, "state": "uploaded", "size": len(data),
                "digest": f"sha256:{sha(data)}", "data": data}

    def put(self, tag, name, data):
        release = self.release(tag)
        release["assets"] = [a for a in release["assets"] if a["name"] != name] + [self.asset(name, data)]

    def drop(self, tag, name):
        self.release(tag)["assets"] = [a for a in self.release(tag)["assets"] if a["name"] != name]

    def download(self, url, limit):
        self.downloads.append(url)
        path = url.removeprefix("https://github.com/")
        owner, name, _, _, tag, file = path.split("/")
        release = self.release(urllib.parse.unquote(tag), f"{owner}/{name}")
        for asset in release["assets"] if release else ():
            if asset["name"] == urllib.parse.unquote(file) and asset["state"] == "uploaded":
                return asset["data"][:limit + 1]
        raise release_index.Missing(f"::error::{url} does not exist")

    def add(self, tag, title, commit, files, published, signers, prerelease=True,
            repository=release_index.REPOSITORY):
        sums = "".join(f"{sha(data)}  {name}\n" for name, data in files.items()).encode()
        signed = {name: signature(f"horizon release {signer}\n".encode() + sums).encode()
                  for name, signer in signers.items()}
        self.repositories[repository].append(
            {"id": int(sha(tag.encode())[:8], 16), "tag_name": tag, "name": title, "target_commitish": commit, "draft": False, "prerelease": prerelease,
             "published_at": published,
             "assets": [self.asset(n, d) for n, d in {**files, "SHA256SUMS": sums, **signed}.items()]})

    def game(self, channel, day, commit, mc="26.3", versioned=False, tag=None, facts=(), published=None,
             files=(LINUX,)):
        build = tag if channel == "stable" else train.build_tag(channel, day, commit, target=mc, versioned=versioned)
        title = (f"Sunrise {tag}" if channel == "stable"
                 else train.build_title(channel, day, commit, target=mc, versioned=versioned))
        contents = {name: f"{name} of {build}".encode() for name in files}
        contents["sdk.json"] = self.sdk_index(commit, mc, day)
        if facts is not None:
            contents["sunrise-release.json"] = json.dumps(
                {"contract": 1, "launcher_min": "1.0.0", "channel": channel, "build": build, "commit": commit,
                 "version_id": mc, "protocol": 777, **dict(facts)}).encode()
        signers = {"SHA256SUMS.sig": tag if channel == "stable" else build.rsplit("-", 4)[0]}
        if channel != "stable":
            signers["SHA256SUMS.v2.sig"] = build
        # The Stable is created from its tag alone: GitHub then names the default branch as its target.
        target = "main" if channel == "stable" and facts is not None else commit
        self.add(tag or build, title, target, contents, published or at(day), signers, channel != "stable")

    @staticmethod
    def sdk_archives(commit, targets=SDK_TARGETS):
        names = [f"{kind}-{target}.tar.xz" for target in targets for kind in ("runtime", "api", "engine")]
        return {name: f"{name} {commit}".encode() for name in [*names, "api-source.tar.xz", "build-data.tar.xz"]}

    @classmethod
    def sdk_index(cls, commit, mc, day, targets=SDK_TARGETS):
        return json.dumps({"schema": 1, "build": {"commit": commit, "game": mc, "date": day}, "package_format": 6,
                           "toolchain": {"rust": "1.99.1"}, "content_api": "0.2",
                           "assets": {name: {"sha256": sha(data), "size": len(data)}
                                      for name, data in cls.sdk_archives(commit, targets).items()}}).encode()

    def sdk(self, day, commit, mc="26.3", targets=SDK_TARGETS, index=None):
        files = {**self.sdk_archives(commit, targets), "sdk.json": index or self.sdk_index(commit, mc, day, targets)}
        self.add(f"sdk-{commit}", f"Mod SDK {commit[:10]}", commit, files, at(day, 1),
                 {"SHA256SUMS.sig": f"sdk-{commit}"})

    def launcher(self, version, day="2026-12-01", mirrored=True, mirror_files=None):
        files = {"sunrise-launcher-setup.exe": version.encode()}
        self.add(f"launcher@{version}", f"Sunrise Launcher {version}", "main", files, at(day),
                 {"SHA256SUMS.sig": f"launcher@{version}"})
        if mirrored:
            self.add(f"v{version}", f"Sunrise Launcher {version}", "main", mirror_files or files, at(day),
                     {"SHA256SUMS.sig": f"v{version}"}, False, release_index.LAUNCHER_REPOSITORY)

    # What IndexRelease does through the API; from step `fail_from` on every write fails, the first one perhaps
    # after it was applied.
    def write(self, apply):
        self.steps += 1
        if self.fail_from is not None and self.steps >= self.fail_from:
            if self.fail_applies and self.steps == self.fail_from:
                apply()
            if self.fails_once:
                self.fail_from = None
            raise SystemExit("::error::the network is down")
        apply()

    def get(self):
        return self.release(release_index.TAG)

    def create(self):
        self.write(lambda: self.repositories[release_index.REPOSITORY].append(
            {"id": 1, "tag_name": release_index.TAG, "name": "Release index", "target_commitish": "main", "draft": False,
             "prerelease": True, "published_at": at("2026-12-23"), "assets": []}))

    def upload(self, name, data):
        self.write(lambda: self.get()["assets"].append(self.asset(name, data)))

    def delete(self, asset):
        self.write(lambda: self.get().update(assets=[a for a in self.get()["assets"] if a["id"] != asset]))

    def rename(self, asset, name):
        self.write(lambda: next(a for a in self.get()["assets"] if a["id"] == asset).update(name=name))


def realistic(lines, builds, spare_sdks, launchers, withheld):
    """A document as large as its counts allow: every build of its own commit, with today's files and an SDK."""
    ids = itertools.count(1)
    made, sdks = [], []
    names = [*GAME_FILES, "sdk.json", "sunrise-release.json"]
    targets = {target: ["api", "engine", "runtime", "tool"] for target in (*SDK_TARGETS, "x86_64-apple-darwin")}
    digest = "a" * 64

    def sdk(game, commit):
        sdks.append({"id": 100_000_000, "commit": commit, "game": game, "date": "2026-12-19", "published": at("2026-12-20"),
                     "sums": digest, "index": digest, "package_format": 6, "content_api": "0.2", "rust": "1.99.1",
                     "targets": targets})

    for game in [f"26.{minor}.1" for minor in range(13, 13 - lines, -1)]:
        line = {"game": game}
        for channel in release_index.CHANNELS:
            entries = []
            for number in range(builds):
                commit, day = commit_of(next(ids)), f"2026-12-{number + 1:02}"
                build = (f"{game}-10.10.{number}" if channel == "stable"
                         else train.build_tag(channel, day, commit, target=game, versioned=True))
                tag = f"nightly-{game}-{day}" if channel == "nightly" else build
                title = (f"Sunrise {tag}" if channel == "stable"
                         else train.build_title(channel, day, commit, target=game, versioned=True))
                entries.append({"id": 100_000_000, "tag": tag, "build": build, "title": title, "commit": commit, "published": at(day),
                                "sums": digest, "sdk": digest, "assets": dict.fromkeys(names, 100_000_000),
                                "release": {"contract": 1, "launcher_min": "1.10.10", "protocol": 1000}})
                sdk(game, commit)
            entries = release_index.newest_first(channel, entries)
            line[channel] = {"latest": entries[0]["tag"], "older": 100 if builds == 10 else 0, "builds": entries}
        made.append(line)
        for _ in range(spare_sdks):
            sdk(game, commit_of(next(ids)))
    versions = [f"1.10.{patch}" for patch in range(launchers, 0, -1)]
    releases = [{"id": 100_000_000, "version": v, "tag": f"launcher@{v}", "published": at("2026-12-21"), "sums": digest,
                 "mirror": {"repository": release_index.LAUNCHER_REPOSITORY, "tag": f"v{v}"},
                 "assets": {f"sunrise-launcher-windows-x86_64-{n}.AppImage": 100_000_000 for n in range(6)}}
                for v in versions]
    sdks.sort(key=lambda entry: (entry["published"], entry["commit"]), reverse=True)
    return {"kind": release_index.KIND, "schema": 1, "repository": release_index.REPOSITORY, "serial": SERIAL,
            "generated": at("2026-12-23"), "lines": made, "older_lines": 0, "sdks": sdks, "older_sdks": 100,
            "launcher": {"latest": versions[0], "older": 0, "releases": releases},
            "withheld": [{"tag": f"sdk-{commit_of(next(ids))}", "reason": "mirror-mismatch"} for _ in range(withheld)],
            "withheld_more": 0}


@needs_pass_fds
@needs_ed25519_openssl()
class ReleaseIndexTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.hub, self.log = Hub(), io.StringIO()
        secrets = {"RELEASE_SIGNING_KEY": base64.b64encode(KEY).decode()}
        for patch in (mock.patch.object(release_index, "download", lambda *a: self.hub.download(*a)),
                      mock.patch.object(release_index, "list_releases", lambda r: self.hub.list(r)),
                      mock.patch.object(release_index.time, "sleep"),
                      mock.patch.object(nightly, "release_keys", lambda: [PUBLIC]),
                      mock.patch.dict(os.environ, secrets), contextlib.redirect_stdout(self.log)):
            self.enterContext(patch)
        for name in ("RELEASE_SIGNING_KEY_NEXT", "GITHUB_OUTPUT"):
            os.environ.pop(name, None)

    def catalog(self):
        with ThreadPoolExecutor(4) as pool:
            repositories = (release_index.REPOSITORY, release_index.LAUNCHER_REPOSITORY)
            document = release_index.Catalog(*map(self.hub.list, repositories), [PUBLIC], pool).document(SERIAL, NOW)
        release_index.validate(release_index.canonical(document))
        return document

    def signed(self, serial=SERIAL, document=None):
        file = self.work / release_index.INDEX
        document = {**(document or realistic(1, 1, 0, 1, 0)), "serial": serial}
        file.write_bytes(release_index.canonical(document))
        release_index.sign(file)
        return file

    def refused(self, call, *arguments, says=""):
        with self.assertRaises(SystemExit) as stopped:
            call(*arguments)
        self.assertRegex(str(stopped.exception), f"^::error::.*{says}")

    def tags(self, document, channel, line=0):
        return [build["tag"] for build in document["lines"][line][channel]["builds"]]

    # Signing

    def test_a_signature_passes_only_as_a_release_index(self):
        file = self.signed()
        data, line = file.read_bytes(), (self.work / release_index.SIGNATURE).read_bytes()
        self.assertEqual(release_index.verify(file, [PUBLIC])[2]["serial"], SERIAL)
        self.assertEqual(line.decode(), signature(b"sunrise release-index v1\n" + data))
        self.assertEqual(release_index.verifying_lines(b"horizon release release-index\n" + data, line, [PUBLIC]), [])
        (self.work / release_index.SIGNATURE).write_text(signature(b"horizon release release-index\n" + data))
        self.refused(release_index.verify, file, [PUBLIC], says="not signed")
        (self.work / release_index.SIGNATURE).write_bytes(line)
        file.write_bytes(data[:-1] + b" \n")
        self.refused(release_index.verify, file, [PUBLIC], says="not signed")

    def test_each_set_key_signs_and_one_known_key_is_enough(self):
        os.environ["RELEASE_SIGNING_KEY_NEXT"] = base64.b64encode(NEXT_KEY).decode()
        file = self.signed()
        lines = (self.work / release_index.SIGNATURE).read_text().splitlines()
        message = release_index.PREFIX + file.read_bytes()
        self.assertEqual([line + "\n" for line in lines], [signature(message), signature(message, NEXT_KEY)])
        (self.work / release_index.SIGNATURE).write_text("not base64\n" + "\n".join(reversed(lines)))
        release_index.verify(file, [PUBLIC])

    def test_signing_needs_a_valid_document_and_a_usable_key(self):
        file = self.signed()
        for value, says in (("", "no signing key"), ("bm90IGEga2V5", "RELEASE_SIGNING_KEY"), ("%", "PKCS#8")):
            os.environ["RELEASE_SIGNING_KEY"] = value
            self.refused(release_index.sign, file, says=says)
            self.assertFalse((self.work / release_index.SIGNATURE).exists())
        file.write_text("{}\n")
        self.refused(release_index.sign, file, True, says="fields")

    def test_the_private_key_reaches_openssl_only_through_a_pipe(self):
        calls, real = [], subprocess.run

        def spy(command, **options):
            folder = Path(command[command.index("-in") + 1]).parent
            calls.append((command, options, [f.read_bytes() for f in folder.iterdir()]))
            return real(command, **options)

        with mock.patch.object(release_index.subprocess, "run", spy):
            self.signed()
        (command, options, files), = calls
        encoded = base64.b64encode(KEY).decode()
        self.assertRegex(" ".join(command), r"-inkey /dev/fd/\d+ ")
        self.assertEqual(len(options["pass_fds"]), 1)
        self.assertEqual(list(options["env"]), ["PATH"])
        self.assertNotIn(encoded, " ".join(command) + self.log.getvalue())
        self.assertFalse([data for data in files if KEY in data or encoded.encode() in data])

    def test_sign_and_authorize_run_from_a_checkout_of_this_file_alone(self):
        file = self.signed()
        script = self.work / "alone" / "tools" / "ci" / "release_index.py"
        script.parent.mkdir(parents=True)
        shutil.copy(release_index.__file__, script)
        env = {"PATH": os.environ["PATH"], "EVENT": "schedule", "GITHUB_REF": "refs/heads/main",
               "GITHUB_REPOSITORY": "sunrise-org/sunrise"}
        for arguments in (["sign", str(file), "--ephemeral"], ["authorize"]):
            done = subprocess.run([sys.executable, "-I", str(script), *arguments], env=env, capture_output=True,
                                  text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
        public = (self.work / "ephemeral.pub").read_text().strip()
        self.assertEqual(len(base64.b64decode(public)), 32)
        release_index.verify(file, release_index.trusted_keys(public))
        self.refused(release_index.verify, file, [PUBLIC], says="not signed")

    # Schema

    def test_the_document_is_canonical_and_strictly_checked(self):
        good = realistic(2, 2, 1, 2, 2)
        data = release_index.canonical(good)
        self.assertEqual(release_index.validate(data), good)
        self.assertTrue(data.startswith(b'{"generated":"') and data.endswith(b"}\n") and "·".encode() in data)
        self.refused(release_index.validate, json.dumps(good).encode(), says="canonical")
        self.refused(release_index.validate, data + b" " * release_index.MAX_INDEX, says="limit")
        self.refused(release_index.validate, b"\xff", says="not JSON")
        build = ("lines", 0, "nightly", "builds", 0)
        changes = [
            (("schema",), True), (("kind",), "other"), (("repository",), "someone/else"), (("serial",), -1),
            (("serial",), 1.5), (("extra",), 1), (("generated",), "2026-13-01T00:00:00Z"),
            (("lines",), good["lines"][::-1]), (("lines",), good["lines"][:1] * 2), (("older_lines",), 1),
            (("lines", 0, "game"), "26.04"), (("lines", 0, "nightly", "latest"), None),
            (("lines", 0, "nightly", "older"), 1), (("lines", 0, "nightly", "builds"), []),
            (("lines", 0, "stable", "builds"), good["lines"][0]["stable"]["builds"][::-1]),
            ((*build, "tag"), "nightly"), ((*build, "title"), "Nightly"), ((*build, "commit"), "f" * 40),
            ((*build, "sums"), "A" * 64), ((*build, "release"), None), ((*build, "release", "contract"), "1"),
            ((*build, "sdk"), None), ((*build, "assets"), {}), ((*build, "assets", "a/b"), 1),
            ((*build, "published"), "yesterday"), (("sdks",), good["sdks"][::-1]), (("sdks", 0, "game"), "26.3"),
            (("sdks", 0, "targets", "x"), []), (("launcher", "latest"), "9.9.9"),
            (("launcher", "releases", 0, "mirror", "tag"), "v0.0.1"), (("withheld", 0, "reason"), "other"),
            (("withheld", 0, "tag"), "launcher@1.10.1"), (("withheld_more",), 1)]
        for path, value in changes:
            with self.subTest(path=path, value=value):
                document = copy.deepcopy(good)
                place = document
                for step in path[:-1]:
                    place = place[step]
                place[path[-1]] = value
                self.refused(release_index.validate, release_index.canonical(document))

    def test_the_largest_index_stays_under_the_readers_limit(self):
        largest = release_index.canonical(realistic(4, 10, 10, 20, 20))
        typical = release_index.canonical(realistic(2, 5, 5, 20, 1))
        release_index.validate(typical)
        print(f"release index: {len(typical)} bytes typical, {len(largest)} at every cap", file=sys.stderr)
        self.assertLess(len(largest), release_index.MAX_INDEX)
        release_index.validate(largest)
        for over in (realistic(5, 1, 0, 1, 0), realistic(1, 11, 0, 1, 0), realistic(1, 1, 11, 1, 0),
                     realistic(1, 1, 0, 21, 0), realistic(1, 1, 0, 1, 21)):
            self.refused(release_index.validate, release_index.canonical(over))

    # Building

    def test_lists_every_line_newest_first(self):
        hub, days = self.hub, [f"2026-12-{day:02}" for day in range(1, 20)]
        old, new, patch = commit_of(1), commit_of(2), commit_of(3)
        hub.game("nightly", days[1], old, tag="nightly")
        hub.game("nightly", days[0], commit_of(9), tag=f"nightly-{days[0]}", facts=None)
        hub.game("dev", days[2], old)
        hub.game("nightly", days[4], new, "26.4", True, tag=f"nightly-26.4-{days[4]}", published=at(days[4], 9))
        hub.game("nightly", days[4], new, "26.4", True, tag="nightly-26.4", published=at(days[4], 3))
        hub.game("stable", days[5], new, "26.4", tag="26.4-0.9.0")
        hub.game("stable", days[6], new, "26.4", tag="26.4-0.10.0")
        hub.game("dev", days[3], patch, "26.4.1", True)
        hub.sdk(days[1], old)
        hub.sdk(days[4], new, "26.4")
        hub.launcher("1.9.0")
        hub.launcher("1.10.0")
        hub.launcher("1.0.1", mirrored=False)
        for tag in ("mod-tool", "mixins-tool-a-b", "verifier@1.0.0", "launcher@1.2.3-rc1", "nightly-source/x"):
            hub.add(tag, tag, "main", {"a": b"a"}, at(days[9]), {})
        hub.game("dev", days[9], commit_of(8))
        hub.repositories[release_index.REPOSITORY][-1]["draft"] = True
        document = self.catalog()
        self.assertEqual([line["game"] for line in document["lines"]], ["26.4.1", "26.4", "26.3"])
        self.assertEqual(self.tags(document, "nightly", 1), ["nightly-26.4", f"nightly-26.4-{days[4]}"])
        self.assertEqual(self.tags(document, "stable", 1), ["26.4-0.10.0", "26.4-0.9.0"])
        self.assertEqual(self.tags(document, "nightly", 2), ["nightly", f"nightly-{days[0]}"])
        self.assertEqual(self.tags(document, "dev", 2), [f"dev-{days[2]}-{old[:7]}"])
        rolling, legacy = document["lines"][2]["nightly"]["builds"]
        self.assertEqual(rolling["build"], f"nightly-{days[1]}-{old[:7]}")
        self.assertEqual(rolling["release"], {"contract": 1, "launcher_min": "1.0.0", "protocol": 777})
        self.assertIsNone(legacy["release"])
        self.assertEqual([(s["commit"], s["game"]) for s in document["sdks"]], [(new, "26.4"), (old, "26.3")])
        self.assertEqual(document["sdks"][1]["index"], rolling["sdk"])
        self.assertEqual(document["sdks"][0]["targets"], {t: ["api", "engine", "runtime"] for t in SDK_TARGETS})
        self.assertEqual([r["version"] for r in document["launcher"]["releases"]], ["1.10.0", "1.9.0", "1.0.1"])
        self.assertIsNone(document["launcher"]["releases"][2]["mirror"])
        self.assertEqual(document["withheld"], [])
        self.assertIn("/launcher@1.9.0/", " ".join(hub.downloads))

    def test_retention_keeps_the_sdks_of_old_listed_builds_and_reads_nothing_it_drops(self):
        hub = self.hub
        for number in range(1, 13):
            hub.game("dev", f"2026-11-{number:02}", commit_of(number))
        for number in range(3, 26):
            hub.sdk(f"2026-11-{number:02}", commit_of(number))
        document = self.catalog()
        self.assertEqual(self.tags(document, "dev"),
                         [f"dev-2026-11-{n:02}-{commit_of(n)[:7]}" for n in range(12, 2, -1)])
        self.assertEqual(document["lines"][0]["dev"]["older"], 2)
        listed = [int(sdk["commit"][:7], 16) for sdk in document["sdks"]]
        self.assertEqual(listed, [*range(25, 15, -1), *range(12, 2, -1)])
        self.assertEqual(document["older_sdks"], 3)
        self.assertFalse([url for url in hub.downloads if "/dev-2026-11-02-" in url])

    def test_a_line_with_few_sdks_does_not_make_the_build_read_every_sdk(self):
        hub = self.hub
        for commit, mc in ((commit_of(1), "26.3"), (commit_of(900), "26.4")):
            hub.game("dev", "2026-12-01", commit, mc=mc, versioned=mc != "26.3")
        hub.sdk("2026-10-01", commit_of(1))
        for number in range(2, 32):
            hub.sdk(f"2026-11-{number - 1:02}", commit_of(number))
        with mock.patch.object(release_index, "SDK_SCAN", 16):
            document = self.catalog()
        read = {url.split("/")[-2] for url in hub.downloads if "/sdk-" in url}
        # Two batches of the newest, then only the SDK of a listed build.
        self.assertEqual(len(read), 17)
        self.assertEqual([int(sdk["commit"][:7], 16) for sdk in document["sdks"]], [*range(31, 21, -1), 1])
        self.assertEqual(document["older_sdks"], 20)

    def test_a_macos_attach_and_its_removal_show_in_the_index(self):
        hub, commit, day = self.hub, commit_of(1), "2026-12-01"
        seen = []
        for attached in (False, True, False):
            hub.repositories[release_index.REPOSITORY].clear()
            targets = SDK_TARGETS if attached else SDK_TARGETS[:-1]
            hub.game("nightly", day, commit, tag="nightly", files=(LINUX, MACOS) if attached else (LINUX,))
            hub.sdk(day, commit, targets=targets)
            document = self.catalog()
            self.assertEqual(MACOS in document["lines"][0]["nightly"]["builds"][0]["assets"], attached)
            self.assertEqual("aarch64-apple-darwin" in document["sdks"][0]["targets"], attached)
            seen.append(document)
        self.assertEqual(seen[0], seen[2])

    def test_each_inconsistent_release_is_withheld_and_an_older_one_takes_its_place(self):
        days = [f"2026-12-{day:02}" for day in range(1, 12)]
        newest = f"dev-{days[-1]}-{commit_of(11)[:7]}"
        sums = lambda hub, tag: next(a["data"] for a in hub.release(tag)["assets"] if a["name"] == "SHA256SUMS")

        def edit(**values):
            return lambda hub: hub.release(newest).update(values)

        def signed_for(signer, name="SHA256SUMS.v2.sig", key=KEY):
            return lambda hub: hub.put(newest, name, signature(
                f"horizon release {signer}\n".encode() + sums(hub, newest), key).encode())

        def rebuilt(**facts):
            def change(hub):
                hub.repositories[release_index.REPOSITORY].pop()
                hub.game("dev", days[-1], commit_of(11), facts=facts)
            return change

        cases = {
            "a file is gone": (lambda hub: hub.drop(newest, LINUX), "asset-mismatch"),
            "a file has other bytes": (lambda hub: hub.put(newest, LINUX, b"other"), "asset-mismatch"),
            "a file is half uploaded": (lambda hub: hub.release(newest)["assets"][0].update(state="starter"),
                                        "asset-mismatch"),
            "SHA256SUMS is gone": (lambda hub: hub.drop(newest, "SHA256SUMS"), "asset-mismatch"),
            "it is unsigned": (lambda hub: hub.drop(newest, "SHA256SUMS.v2.sig"), "bad-signature"),
            "it is signed for the channel": (signed_for("dev"), "bad-signature"),
            "another key signed it": (signed_for(newest, key=NEXT_KEY), "bad-signature"),
            "the title names another day": (edit(name=f"Dev {days[0]} · {commit_of(11)[:7]}"), "bad-metadata"),
            "its target is a branch": (edit(target_commitish="main"), "bad-metadata"),
            "its target is another commit": (edit(target_commitish="0" * 40), "bad-metadata"),
            "it is no pre-release": (edit(prerelease=False), "bad-metadata"),
            "another channel": (rebuilt(channel="nightly"), "bad-metadata"),
            "another commit": (rebuilt(commit="0" * 40), "bad-metadata"),
            "another game line": (rebuilt(version_id="26.4"), "bad-metadata"),
            "no launcher_min": (rebuilt(launcher_min=None), "bad-metadata"),
        }
        base = Hub()
        for number, day in enumerate(days, 1):
            base.game("dev", day, commit_of(number))
        for name, (change, reason) in cases.items():
            with self.subTest(name):
                self.hub = copy.deepcopy(base)
                change(self.hub)
                document = self.catalog()
                self.assertEqual(document["withheld"], [{"tag": newest, "reason": reason}])
                self.assertEqual(self.tags(document, "dev")[-1], f"dev-{days[0]}-{commit_of(1)[:7]}")
                self.assertEqual((len(self.tags(document, "dev")), document["lines"][0]["dev"]["older"]), (10, 0))
                self.assertIn(f"::warning::{newest} is withheld ({reason})", self.log.getvalue())

    def test_lines_sdks_and_launchers_withhold_too(self):
        hub, day = self.hub, "2026-12-01"
        hub.game("nightly", day, commit_of(1), tag="nightly")
        hub.game("nightly", day, commit_of(2), "26.4", True, tag="nightly-26.4", facts=None)
        hub.game("stable", day, commit_of(1), tag="26.3-0.1.0")
        hub.release("26.3-0.1.0")["prerelease"] = True
        hub.sdk(day, commit_of(1), "26.4")
        hub.sdk("2026-12-02", commit_of(4), index=hub.sdk_index(commit_of(4), "26.3", day).replace(
            commit_of(4).encode(), commit_of(5).encode()))
        hub.sdk("2026-12-03", commit_of(6), index=hub.sdk_index(commit_of(6), "26.3", day).replace(b"0.2", b" "))
        hub.sdk("2026-12-04", commit_of(7), targets=SDK_TARGETS[:1],
                index=hub.sdk_index(commit_of(7), "26.3", day))
        hub.sdk("2026-12-05", commit_of(8))
        hub.release(f"sdk-{commit_of(8)}")["target_commitish"] = "main"
        hub.launcher("1.0.0")
        hub.launcher("1.1.0", mirror_files={"sunrise-launcher-setup.exe": b"other"})
        document = self.catalog()
        self.assertEqual({entry["tag"]: entry["reason"] for entry in document["withheld"]},
                         {"nightly-26.4": "bad-metadata", "26.3-0.1.0": "bad-metadata",
                          "launcher@1.1.0": "mirror-mismatch",
                          **{f"sdk-{commit_of(n)}": "bad-metadata" for n in (1, 4, 6, 7, 8)}})
        self.assertEqual([line["game"] for line in document["lines"]], ["26.3"])
        self.assertEqual((document["sdks"], document["older_sdks"], document["launcher"]["latest"]), ([], 0, "1.0.0"))

    def test_a_download_that_keeps_failing_fails_the_build(self):
        self.hub.game("nightly", "2026-12-01", commit_of(1), tag="nightly")
        real, calls = self.hub.download, []

        def flaky(failures, answer):
            def download(url, limit):
                calls.append(url)
                if url.endswith("SHA256SUMS") and calls.count(url) <= failures:
                    return answer()
                return real(url, limit)
            return download

        def raises(error):
            def answer():
                raise error
            return answer

        for answer in (raises(OSError("reset")), raises(release_index.Missing("::error::404")), lambda: b"moved"):
            for failures, works in ((2, True), (3, False)):
                calls.clear()
                with mock.patch.object(release_index, "download", flaky(failures, answer)):
                    if works:
                        self.assertEqual(self.catalog()["withheld"], [])
                    else:
                        self.refused(self.catalog)
        self.hub.repositories[release_index.REPOSITORY].clear()
        self.refused(self.catalog, says="empty index")

    # Publishing

    def live(self):
        return {asset["name"]: asset["data"] for asset in (self.hub.get() or {"assets": []})["assets"]}

    def test_publishes_and_refuses_an_index_that_is_not_newer(self):
        release_index.publish(self.signed(SERIAL), self.hub)
        first = self.live()
        self.assertEqual(first, {name: (self.work / name).read_bytes()
                                 for name in (release_index.INDEX, release_index.SIGNATURE)})
        other = realistic(1, 1, 0, 2, 0)
        for serial, document in ((SERIAL, other), (SERIAL - 1, None)):
            self.refused(release_index.publish, self.signed(serial, document), self.hub, says="serial")
        self.assertEqual(self.live(), first)
        release_index.publish(self.signed(SERIAL + 1), self.hub)
        self.assertEqual(json.loads(self.live()[release_index.INDEX])["serial"], SERIAL + 1)
        self.assertEqual(len(self.live()[release_index.SIGNATURE].splitlines()), 2)
        release_index.publish(self.signed(SERIAL + 2), self.hub)
        self.assertEqual(len(self.live()[release_index.SIGNATURE].splitlines()), 2)

    def test_an_interrupted_swap_never_shows_a_wrong_pair_and_a_rerun_repairs_it(self):
        release_index.publish(self.signed(SERIAL), self.hub)
        before, file = copy.deepcopy(self.hub), self.signed(SERIAL + 1)
        self.hub.steps = 0
        release_index.publish(file, self.hub)
        steps = self.hub.steps
        self.assertEqual(steps, 6)
        for step, applied in itertools.product(range(1, steps + 1), (False, True)):
            with self.subTest(step=step, applied=applied):
                self.hub = copy.deepcopy(before)
                self.hub.steps, self.hub.fail_from, self.hub.fail_applies = 0, step, applied
                with contextlib.suppress(SystemExit):
                    release_index.publish(file, self.hub)
                live = self.live()
                if release_index.INDEX in live and release_index.SIGNATURE in live:
                    self.assertTrue(release_index.verifying_lines(
                        release_index.PREFIX + live[release_index.INDEX], live[release_index.SIGNATURE], [PUBLIC]))
                self.hub.fail_from = None
                if live.get(release_index.INDEX) != file.read_bytes():
                    release_index.publish(file, self.hub)
                live = self.live()
                self.assertEqual(set(live), {release_index.INDEX, release_index.SIGNATURE})
                self.assertEqual(live[release_index.INDEX], file.read_bytes())
                self.assertTrue(release_index.verifying_lines(release_index.PREFIX + file.read_bytes(),
                                                              live[release_index.SIGNATURE], [PUBLIC]))

    def test_one_failed_call_does_not_stop_a_publish(self):
        release_index.publish(self.signed(SERIAL), self.hub)
        before, file = copy.deepcopy(self.hub), self.signed(SERIAL + 1)
        for step, applied in itertools.product(range(1, 7), (False, True)):
            with self.subTest(step=step, applied=applied):
                self.hub = copy.deepcopy(before)
                self.hub.steps, self.hub.fail_from, self.hub.fail_applies = 0, step, applied
                self.hub.fails_once = True
                release_index.publish(file, self.hub)
                self.assertEqual(self.live(), {name: data for name, data in self.live().items()
                                               if name in (release_index.INDEX, release_index.SIGNATURE)})
                self.assertEqual(self.live()[release_index.INDEX], file.read_bytes())

    def test_an_index_left_under_its_temporary_name_still_refuses_an_older_one(self):
        release_index.publish(self.signed(SERIAL + 5), self.hub)
        newest = self.live()[release_index.INDEX]
        for name in (release_index.INDEX, release_index.SIGNATURE):
            next(a for a in self.hub.get()["assets"] if a["name"] == name)["name"] = name + ".next"
        self.refused(release_index.publish, self.signed(SERIAL + 4), self.hub, says="serial")
        release_index.publish(self.signed(SERIAL + 5), self.hub)
        self.assertEqual(self.live()[release_index.INDEX], newest)

    def test_the_old_index_keeps_verifying_until_its_own_swap(self):
        release_index.publish(self.signed(SERIAL), self.hub)
        old, before = self.live()[release_index.INDEX], copy.deepcopy(self.hub)
        # Stopped after the signature's swap; or with the signature under its temporary name, then in a rerun after it.
        # The rerun finds the signature uploaded, so its second write is the index's upload.
        for stops in ((4,), (3, 2)):
            self.hub = copy.deepcopy(before)
            for stop in stops:
                self.hub.steps, self.hub.fail_from = 0, stop
                self.refused(release_index.publish, self.signed(SERIAL + 1), self.hub)
            live = self.live()
            self.assertEqual(live[release_index.INDEX], old)
            self.assertTrue(release_index.verifying_lines(release_index.PREFIX + old, live[release_index.SIGNATURE],
                                                          [PUBLIC]))

    def test_build_reports_a_change_only_when_the_releases_changed(self):
        self.hub.game("nightly", "2026-12-01", commit_of(1), tag="nightly")
        for change, expected in ((None, "true"), (None, "false"), (lambda: self.hub.launcher("1.0.0"), "true"),
                                 (lambda: self.hub.put(release_index.TAG, release_index.SIGNATURE, b"x\n"), "true")):
            if change:
                change()
            output = self.work / "output"
            output.unlink(missing_ok=True)
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
                release_index.build(self.work)
            self.assertEqual(output.read_text(), f"changed={expected}\n")
            file = self.work / release_index.INDEX
            if self.hub.get() is None or expected == "true":
                release_index.sign(file)
                release_index.publish(file, self.hub)
        self.assertIn("::warning::the live release index does not verify", self.log.getvalue())

    def test_a_signature_under_its_temporary_name_is_a_change(self):
        self.hub.game("nightly", "2026-12-01", commit_of(1), tag="nightly")
        release_index.build(self.work)
        release_index.sign(self.work / release_index.INDEX)
        release_index.publish(self.work / release_index.INDEX, self.hub)
        next(a for a in self.hub.get()["assets"] if a["name"] == release_index.SIGNATURE)["name"] += ".next"
        release_index.build(self.work)
        self.assertTrue(self.log.getvalue().endswith("changed=true\n"))

    def test_a_list_that_lacks_a_public_release_stops_the_build(self):
        self.hub.game("nightly", "2026-12-01", commit_of(1), tag="nightly")
        self.hub.sdk("2026-12-01", commit_of(1))
        self.hub.launcher("1.0.0")
        release_index.build(self.work)
        release_index.sign(self.work / release_index.INDEX)
        release_index.publish(self.work / release_index.INDEX, self.hub)
        whole = self.hub.list(release_index.REPOSITORY)
        for tag in ("nightly", f"sdk-{commit_of(1)}", "launcher@1.0.0", "v1.0.0"):
            def stale(repository, tag=tag):
                return [r for r in self.hub.list(repository) if r["tag_name"] != tag]
            with self.subTest(tag=tag), mock.patch.object(release_index, "list_releases", stale):
                self.refused(release_index.build, self.work, says=tag)
        self.assertEqual(self.hub.list(release_index.REPOSITORY), whole)
        # Really removed: its public address answers 404.
        releases = self.hub.repositories[release_index.REPOSITORY]
        releases.remove(self.hub.release(f"sdk-{commit_of(1)}"))
        release_index.build(self.work)
        self.assertEqual(json.loads((self.work / release_index.INDEX).read_bytes())["sdks"], [])

    def test_a_stable_takes_its_commit_from_its_signed_file(self):
        for mc, target in (("26.3", "main"), ("26.4", "main"), ("26.4.1", commit_of(3))):
            self.hub.game("stable", "2026-12-01", commit_of(3), mc=mc, tag=f"{mc}-0.1.0")
            self.hub.release(f"{mc}-0.1.0").update(target_commitish=target, name="Edited by hand")
        document = self.catalog()
        self.assertEqual(document["withheld"], [])
        self.assertEqual([(line["stable"]["builds"][0]["commit"], line["stable"]["builds"][0]["title"])
                          for line in document["lines"]],
                         [(commit_of(3), f"Sunrise {mc}-0.1.0") for mc in ("26.4.1", "26.4", "26.3")])
        self.hub.release("26.4-0.1.0")["target_commitish"] = commit_of(4)
        self.assertEqual(self.catalog()["withheld"], [{"tag": "26.4-0.1.0", "reason": "bad-metadata"}])

    def test_authorize(self):
        automatic, manual = ("repository_dispatch", "schedule"), ("workflow_dispatch",)
        runs, dry, skipped = "run=true\npublish=true\n", "run=true\npublish=false\n", "run=false\npublish=false\n"
        cases = [(automatic + manual, "", "", "", runs), (automatic + manual, "0", "false", "false", runs),
                 (automatic + manual, "", "", "true", dry), (automatic + manual, "1", "", "true", dry),
                 (automatic + manual, "1", "true", "", runs), (automatic + manual, "1", "true", "true", dry),
                 (automatic, "1", "", "", skipped), (automatic, "1", "false", "", skipped),
                 (manual, "1", "", "", None), (automatic + manual, "", "True", "", None),
                 (automatic + manual, "", "", "1", None), (("push", "release", "pull_request", ""), "", "", "", None)]
        main = {"GITHUB_REF": "refs/heads/main", "GITHUB_REPOSITORY": "sunrise-org/sunrise"}
        wrong = [{"GITHUB_REF": "refs/heads/dev/26.4"}, {"GITHUB_REF": ""}, {"GITHUB_REPOSITORY": "someone/sunrise"}]
        for events, paused, allowed, dry_run, expected in cases:
            for event, place in itertools.product(events, [{}, *wrong]):
                with self.subTest(event=event, paused=paused, allowed=allowed, dry_run=dry_run, place=place):
                    output = self.work / "output"
                    output.write_text("")
                    env = {"EVENT": event, "RELEASES_PAUSED": paused, "ALLOW_PAUSED": allowed, "DRY_RUN": dry_run,
                           "GITHUB_OUTPUT": str(output), **main, **place}
                    with mock.patch.dict(os.environ, env):
                        if expected is None or place:
                            self.refused(release_index.authorize)
                        else:
                            release_index.authorize()
                    self.assertEqual(output.read_text(), "" if place else expected or "")
        self.assertIn("::warning::RELEASES_PAUSED=1", self.log.getvalue())


# How release-index.yml and the publishing workflows use it.
WORKFLOWS = ROOT / ".github/workflows"
INDEX = WORKFLOWS / "release-index.yml"
SIGNER = "tools/ci/release_index.py"
ON_MAIN = "github.ref == 'refs/heads/main'"
DISPATCH = ('gh api --method POST "repos/$GITHUB_REPOSITORY/dispatches" -f event_type=release-index '
            '-f "client_payload[allow_paused]=$ALLOW_PAUSED"')
CALLERS = {"sdk-publish.yml": ["authorize", "publish"], "promote-dev.yml": ["promote"],
           "nightly-build.yml": ["pick", "publish"], "macos-attach.yml": ["attach-sdk", "attach-game"],
           "launcher-bridge.yml": ["fetch", "publish"]}
RAN = ("success", "failure", "cancelled")


def load(name):
    return yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


def evaluate(text, values, failed=False):
    """An expression's value as GitHub reads it. A context missing from `values` is an error, not an empty string."""
    functions = {"always": lambda: True, "cancelled": lambda: False, "failure": lambda: failed,
                 "success": lambda: not failed}
    return Expression(text.strip().removeprefix("${{").removesuffix("}}").strip(), values.__getitem__,
                      functions).value()


def runs(job):
    return [step["run"] for step in job["steps"] if "run" in step]


class ReleaseIndexWiringTests(unittest.TestCase):
    def setUp(self):
        self.workflow = load("release-index.yml")
        self.jobs = self.workflow["jobs"]

    def refreshes(self, name, results, outputs=None, inputs=None):
        """Whether `name`'s release-index job runs, after jobs that ended with `results`."""
        values = {f"needs.{job}.result": result for job, result in results.items()}
        values |= {f"needs.{key}": value for key, value in (outputs or {}).items()}
        values |= {f"inputs.{key}": value for key, value in (inputs or {}).items()}
        text = condition(load(name)["jobs"]["release-index"])
        self.assertRegex(text, r"^always\(\) && ", "GitHub's implicit success() would skip it after a failure")
        return truthy(evaluate(text, values, failed="failure" in results.values()))

    def test_the_triggers(self):
        triggers = self.workflow["on"]
        self.assertEqual(set(triggers), {"repository_dispatch", "schedule", "release", "workflow_dispatch"})
        self.assertEqual(triggers["repository_dispatch"], {"types": ["release-index"]})
        self.assertEqual(triggers["schedule"], [{"cron": "17 5 * * *"}])
        self.assertEqual(triggers["release"], {"types": ["published", "deleted", "unpublished", "edited"]})
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertEqual({name: (spec["type"], spec["default"]) for name, spec in inputs.items()},
                         {"allow_paused": ("boolean", "false"), "dry_run": ("boolean", "false")})

    def test_refreshes_queue_in_one_group_and_a_relay_never_takes_their_place(self):
        for event in ("repository_dispatch", "schedule", "workflow_dispatch"):
            self.assertEqual(concurrency_for(INDEX, event, "a" * 40, run_id="7"), ("release-index", False))
        self.assertEqual(concurrency_for(INDEX, "release", "a" * 40, run_id="7"), ("release-index-relay-7", False))
        self.assertEqual(self.workflow["concurrency"]["queue"], "max")
        self.assertEqual(re.findall(r"cancel-in-progress: *(\S+)", INDEX.read_text()), ["false"])

    def test_only_a_release_event_relays_and_the_index_release_never_does(self):
        def started(event, tag=""):
            values = {"github.event_name": event, "github.event.release.tag_name": tag}
            return [name for name in ("relay", "authorize") if truthy(evaluate(condition(self.jobs[name]), values))]

        self.assertEqual(started("release", "nightly"), ["relay"])
        self.assertEqual(started("release", "release-index"), [])
        for event in ("repository_dispatch", "schedule", "workflow_dispatch"):
            self.assertEqual(started(event), ["authorize"])
        [relay] = runs(self.jobs["relay"])
        self.assertIn(DISPATCH.partition(' -f "client_payload')[0], relay)
        self.assertNotIn("allow_paused", relay)

    def test_a_paused_relay_warns_and_sends_nothing(self):
        [relay] = runs(self.jobs["relay"])
        for paused, sent in (("1", False), ("", True)):
            with self.subTest(paused=paused):
                done = subprocess.run(["bash", "-eo", "pipefail", "-c", 'gh() { echo "SENT $*"; }\n' + relay],
                                      env={"PATH": "/usr/bin:/bin", "RELEASES_PAUSED": paused,
                                           "GITHUB_REPOSITORY": "o/r"},
                                      capture_output=True, text=True, timeout=30, check=True)
                self.assertEqual("SENT" in done.stdout, sent)
                self.assertEqual("::warning::" in done.stdout, not sent)

    def test_authorize_reads_allow_paused_from_the_event_that_started_the_run(self):
        [step] = [step for step in self.jobs["authorize"]["steps"] if step.get("id") == "authorize"]
        for event, payload, asked, expected in (
                ("repository_dispatch", "true", None, "true"), ("repository_dispatch", "false", None, "false"),
                ("workflow_dispatch", None, True, True), ("workflow_dispatch", None, False, False),
                ("schedule", None, None, None)):
            with self.subTest(event=event, payload=payload, asked=asked):
                values = {"github.event_name": event, "github.event.client_payload.allow_paused": payload,
                          "inputs.allow_paused": asked}
                self.assertIs(type(evaluate(step["env"]["ALLOW_PAUSED"], values)), type(expected))
                self.assertEqual(evaluate(step["env"]["ALLOW_PAUSED"], values), expected)

    def test_only_sign_reads_the_release_key_and_it_checks_out_only_the_signer(self):
        self.assertEqual([name for name, job in self.jobs.items() if "secrets." in str(job)], ["sign"])
        sign = self.jobs["sign"]
        self.assertNotIn("secrets.", str({key: value for key, value in sign.items() if key != "steps"}))
        [signing] = [step for step in sign["steps"] if "secrets." in str(step)]
        self.assertIn(f"{SIGNER} sign ", signing["run"])
        for key in ("RELEASE_SIGNING_KEY", "RELEASE_SIGNING_KEY_NEXT"):
            for publish, expected in (("true", "key"), ("false", ""), ("", "")):
                values = {"needs.authorize.outputs.publish": publish, f"secrets.{key}": "key"}
                self.assertEqual(evaluate(signing["env"][key], values), expected)
        for publish, environment, ephemeral in (("true", "release", ""), ("false", "", "yes"), ("", "", "yes")):
            values = {"needs.authorize.outputs.publish": publish}
            self.assertEqual(evaluate(sign["environment"], values), environment)
            self.assertEqual(evaluate(signing["env"]["EPHEMERAL"], values), ephemeral)
        for name in ("authorize", "sign"):
            [checkout] = [step for step in self.jobs[name]["steps"] if "actions/checkout@" in step.get("uses", "")]
            self.assertEqual(checkout["with"], {"sparse-checkout": SIGNER, "sparse-checkout-cone-mode": "false",
                                                "persist-credentials": "false"})

    def test_every_job_after_authorize_requires_main(self):
        after = {name: job for name, job in self.jobs.items() if name not in ("relay", "authorize")}
        self.assertEqual(set(after), {"build", "sign", "publish", "dry-run"})
        for name, job in after.items():
            with self.subTest(job=name):
                self.assertTrue(condition(job).endswith(f" && {ON_MAIN}"))
                self.assertNotIn("||", condition(job))

    def test_a_run_publishes_or_ends_as_a_dry_run(self):
        for publish, expected in (("true", "publish"), ("false", "dry-run")):
            for signed in ("success", "failure"):
                values = {"needs.authorize.outputs.publish": publish, "needs.sign.result": signed,
                          "github.ref": "refs/heads/main"}
                started = [name for name in ("publish", "dry-run")
                           if truthy(evaluate(condition(self.jobs[name]), values))]
                self.assertEqual(started, [expected] if signed == "success" else [])

    def test_only_publish_and_relay_can_write(self):
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        for name, job in self.jobs.items():
            with self.subTest(job=name):
                writes = name in ("publish", "relay")
                self.assertEqual(job["permissions"], {"contents": "write" if writes else "read"})
        self.assertNotIn("environment", self.jobs["publish"])

    def test_no_event_data_is_written_into_a_script_and_every_script_parses(self):
        scripts = [run for job in self.jobs.values() for run in runs(job)]
        scripts += [run for name in CALLERS for run in runs(load(name)["jobs"]["release-index"])]
        for script in scripts:
            with self.subTest(script=script.splitlines()[0]):
                self.assertNotIn("${{", script)
                done = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True, timeout=30)
                self.assertEqual((done.returncode, done.stderr), (0, ""))

    def test_every_publishing_workflow_starts_a_refresh_the_same_way(self):
        for name, needs in CALLERS.items():
            with self.subTest(workflow=name):
                job = load(name)["jobs"]["release-index"]
                self.assertEqual(needs_of(job), needs)
                self.assertEqual(job["permissions"], {"contents": "write"})
                self.assertNotIn("environment", job)
                [step] = job["steps"]
                self.assertIn(f"if {DISPATCH}; then", step["run"])
                self.assertEqual(set(step["env"]), {"GH_TOKEN", "ALLOW_PAUSED"})
                self.assertEqual(step["env"]["GH_TOKEN"], "${{ github.token }}")

    def test_a_refresh_is_retried_and_never_fails_the_release_it_follows(self):
        [script] = runs(load("sdk-publish.yml")["jobs"]["release-index"])
        for name in CALLERS:
            self.assertEqual(runs(load(name)["jobs"]["release-index"]), [script])
        for fails, calls, error in ((0, 1, False), (2, 3, False), (9, 4, True)):
            with self.subTest(fails=fails), tempfile.TemporaryDirectory() as directory:
                stub = f'n=0; sleep() {{ :; }}; gh() {{ echo CALL; n=$((n + 1)); [ "$n" -gt {fails} ]; }}\n'
                done = subprocess.run(["bash", "-eo", "pipefail", "-c", stub + script], capture_output=True, text=True,
                                      timeout=30, check=True,
                                      env={"PATH": "/usr/bin:/bin", "GITHUB_REPOSITORY": "o/r", "ALLOW_PAUSED": "false",
                                           "GITHUB_STEP_SUMMARY": f"{directory}/summary"})
                self.assertEqual((done.stdout.count("CALL"), "::error::" in done.stdout), (calls, error))

    def test_only_a_forced_nightly_and_the_launcher_bridge_refresh_during_a_pause(self):
        allowed = {name: load(name)["jobs"]["release-index"]["steps"][0]["env"]["ALLOW_PAUSED"] for name in CALLERS}
        nightly = allowed.pop("nightly-build.yml")
        self.assertEqual(allowed, {"sdk-publish.yml": "false", "promote-dev.yml": "false",
                                   "macos-attach.yml": "false", "launcher-bridge.yml": "true"})
        for kind in ("nightly", "stable", "dev"):
            for force in (True, False):
                self.assertEqual(evaluate(nightly, {"inputs.kind": kind, "inputs.force": force}),
                                 "true" if kind == "nightly" and force else "false")

    def test_an_sdk_publication_refreshes_unless_it_was_a_draft_or_a_dry_run(self):
        for result in (*RAN, "skipped"):
            for publish in ("true", "false"):
                for draft in (True, False):
                    with self.subTest(result=result, publish=publish, draft=draft):
                        ran = self.refreshes("sdk-publish.yml", {"publish": result},
                                             {"authorize.outputs.publish": publish}, {"draft": draft})
                        self.assertEqual(ran, result != "skipped" and publish == "true" and not draft)

    def test_a_promotion_refreshes_whenever_it_ran(self):
        for result in (*RAN, "skipped"):
            self.assertEqual(self.refreshes("promote-dev.yml", {"promote": result}), result != "skipped")

    def test_a_game_release_refreshes_unless_it_was_a_dev_draft_or_a_dry_run(self):
        for result in (*RAN, "skipped"):
            for publish in ("true", "false"):
                for kind in ("nightly", "stable", "dev"):
                    with self.subTest(result=result, publish=publish, kind=kind):
                        ran = self.refreshes("nightly-build.yml", {"publish": result},
                                             {"pick.outputs.publish": publish}, {"kind": kind})
                        self.assertEqual(ran, result != "skipped" and publish == "true" and kind != "dev")

    def test_a_macos_attach_refreshes_once_after_either_attach_ran(self):
        for sdk in (*RAN, "skipped"):
            for game in (*RAN, "skipped"):
                with self.subTest(sdk=sdk, game=game):
                    self.assertEqual(self.refreshes("macos-attach.yml", {"attach-sdk": sdk, "attach-game": game}),
                                     (sdk, game) != ("skipped", "skipped"))

    def test_a_launcher_release_refreshes_unless_it_was_a_dry_run(self):
        for result in (*RAN, "skipped"):
            for dry_run in ("true", "false", ""):
                with self.subTest(result=result, dry_run=dry_run):
                    ran = self.refreshes("launcher-bridge.yml", {"publish": result},
                                         {"fetch.outputs.dry_run": dry_run})
                    self.assertEqual(ran, result != "skipped" and dry_run == "false")


if __name__ == "__main__":
    unittest.main()
