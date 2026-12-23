#!/usr/bin/env python3
"""The signed index of Sunrise's public releases (.github/workflows/release-index.yml), which the launcher, the site
and the bot read instead of GitHub's API: release-index.json and release-index.json.sig on the release `release-index`.

    release_index.py authorize               whether this event may run and publish: GitHub outputs `run` and `publish`
    release_index.py build OUTDIR            writes OUTDIR/release-index.json from the live releases; output `changed`
    release_index.py sign FILE [--ephemeral] signs FILE into FILE.sig with RELEASE_SIGNING_KEY and
                                             RELEASE_SIGNING_KEY_NEXT, or with a throwaway key (its public key goes to
                                             ephemeral.pub beside FILE)
    release_index.py verify FILE [--key K]   checks FILE and FILE.sig as a reader does, with main's release keys
    release_index.py publish FILE            verifies FILE, then replaces the live signature and index with it

`build` lists each repository once through the API and downloads the small signed files from their public addresses.
A release whose own files disagree is withheld, by name; a download that fails stops the build, so the previous
signed index stays. `authorize` and `sign` run from a checkout holding this file alone: the job with the private keys
runs nothing else of the repository.
"""
from __future__ import annotations

import argparse
import base64
import collections
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "sunrise-org/sunrise"
LAUNCHER_REPOSITORY = "sunrise-org/sunrise-launcher"
KIND = "sunrise-release-index"
TAG = "release-index"
INDEX = "release-index.json"
SIGNATURE = INDEX + ".sig"
PREFIX = b"sunrise release-index v1\n"
KEY_NAMES = ("RELEASE_SIGNING_KEY", "RELEASE_SIGNING_KEY_NEXT")
MAX_INDEX, MAX_SIGNATURE, MAX_SUMS, MAX_RELEASE_FILE, MAX_SDK_INDEX = 262144, 4096, 65536, 65536, 8 << 20
LINES, BUILDS, SDKS, LAUNCHERS, WITHHELD = 4, 10, 10, 20, 20
SDK_SCAN = 100
CHANNELS = ("stable", "nightly", "dev")
REASONS = ("asset-mismatch", "bad-signature", "bad-metadata", "mirror-mismatch")
LEGACY_LINE = "26.3"
TRIES, SWAP_TRIES, TIMEOUT, WORKERS = 3, 12, 30, 8

_NUMBER = "(?:0|[1-9][0-9]*)"
_MC = rf"{_NUMBER}\.{_NUMBER}(?:\.{_NUMBER})?"
_DAY = "[0-9]{4}-[0-9]{2}-[0-9]{2}"
GAME = re.compile(_MC)
SEMVER = re.compile(rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}")
DAY = re.compile(_DAY)
BUILD_ID = re.compile(rf"(nightly|dev)(?:-({_MC}))?-({_DAY})-([0-9a-f]{{7}})")
COMMIT = re.compile("[0-9a-f]{40}")
SHA256 = re.compile("[0-9a-f]{64}")
WORD = re.compile("[0-9A-Za-z.+_-]{1,64}")
NAME = re.compile("[0-9A-Za-z.+_@-]{1,200}")
TITLE = re.compile("[^\x00-\x1f\x7f\ud800-\udfff]{1,200}")
# An SDK archive of one target: a triple, so neither api-source.tar.xz nor build-data.tar.xz.
SDK_ARCHIVE = re.compile(r"([a-z]+)-([a-z0-9_]+(?:-[a-z0-9_]+){2,})\.tar\.xz")


class Missing(SystemExit):
    """A public address that answers 404."""


class Withheld(Exception):
    """A release whose own files disagree, with one of REASONS."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason


def count(value) -> bool:
    return type(value) is int and 0 <= value < 1 << 53


def moment(value) -> bool:
    try:
        return (type(value) is str and re.fullmatch(rf"{_DAY}T[0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}}Z", value) is not None
                and dt.datetime.fromisoformat(value) is not None)
    except ValueError:
        return False


def day(value) -> bool:
    return type(value) is str and DAY.fullmatch(value) is not None and moment(value + "T00:00:00Z")


def nullable(rule):
    return lambda value: value is None or not misfit(value, rule)


def table(keys, rule):
    return lambda value: (type(value) is dict
                          and all(keys.fullmatch(name) and not misfit(item, rule) for name, item in value.items()))


def misfit(value, rule, where: str = "the document") -> str:
    """The first place where `value` breaks `rule` (a pattern, an exact object, a list's item or a test), or ""."""
    if isinstance(rule, re.Pattern):
        return "" if type(value) is str and rule.fullmatch(value) else where
    if isinstance(rule, dict):
        if type(value) is not dict or value.keys() != rule.keys():
            return f"{where}'s set of fields"
        return next(filter(None, (misfit(value[name], rule[name], f"{where}'s {name}") for name in rule)), "")
    if isinstance(rule, list):
        if type(value) is not list:
            return where
        return next(filter(None, (misfit(v, rule[0], f"{where}[{i}]") for i, v in enumerate(value))), "")
    return "" if rule(value) else where


RELEASE = {"contract": lambda v: count(v) and v > 0, "launcher_min": SEMVER, "protocol": count}
BUILD = {"id": count, "tag": NAME, "build": NAME, "title": TITLE, "commit": COMMIT, "published": moment, "sums": SHA256,
         "release": nullable(RELEASE), "sdk": nullable(SHA256),
         "assets": lambda v: bool(v) and table(NAME, count)(v)}
SDK = {"id": count, "commit": COMMIT, "game": GAME, "date": day, "published": moment, "sums": SHA256, "index": SHA256,
       "package_format": count, "content_api": WORD, "rust": WORD,
       "targets": table(NAME, lambda v: bool(v) and not misfit(v, [WORD]) and v == sorted(set(v)))}
MIRROR = {"repository": re.compile(re.escape(LAUNCHER_REPOSITORY)), "tag": NAME}
LAUNCHER = {"id": count, "version": SEMVER, "tag": NAME, "mirror": nullable(MIRROR), "published": moment,
            "sums": SHA256, "assets": BUILD["assets"]}
CHANNEL = {"latest": nullable(NAME), "older": count, "builds": [BUILD]}
DOCUMENT = {"kind": re.compile(KIND), "schema": lambda v: type(v) is int and v == 1,
            "repository": re.compile(re.escape(REPOSITORY)), "serial": count, "generated": moment,
            "lines": [{"game": GAME, **{channel: CHANNEL for channel in CHANNELS}}], "older_lines": count,
            "sdks": [SDK], "older_sdks": count,
            "launcher": {"latest": nullable(SEMVER), "older": count, "releases": [LAUNCHER]},
            "withheld": [{"tag": NAME, "reason": re.compile("|".join(REASONS))}], "withheld_more": count}


def numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def newest_first(channel: str, builds: list[dict]) -> list[dict]:
    """A channel's builds in the index's order. Copies of one build stay together, the rolling tag's first."""
    if channel == "stable":
        return sorted(builds, key=lambda b: numbers(b["tag"].rpartition("-")[2]), reverse=True)
    newest: dict[str, str] = {}
    for build in builds:
        newest[build["build"]] = max(newest.get(build["build"], ""), build["published"])
    return sorted(builds, key=lambda b: (DAY.search(b["build"])[0], newest[b["build"]], b["build"],
                                         DAY.search(b["tag"]) is None, b["published"], b["tag"]), reverse=True)


def canonical(document: dict) -> bytes:
    return (json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


def _names_agree(channel: str, game: str, build: dict) -> bool:
    if channel == "stable":
        return (build["tag"] == build["build"] and build["title"] == f"Sunrise {build['tag']}"
                and re.fullmatch(rf"{re.escape(game)}-{SEMVER.pattern}", build["tag"]))
    parts = BUILD_ID.fullmatch(build["build"])
    if not parts or parts[1] != channel or (parts[2] or LEGACY_LINE) != game or parts[4] != build["commit"][:7]:
        return False
    stem = "-".join(filter(None, (channel, parts[2])))
    title = " ".join(filter(None, (channel.capitalize(), parts[2], parts[3], "·", parts[4])))
    tags = (build["build"],) if channel == "dev" else (stem, f"{stem}-{parts[3]}")
    return day(parts[3]) and build["title"] == title and build["tag"] in tags


def validate(data: bytes) -> dict:
    """The index in `data`, once it is exactly what schema 1 allows a producer to publish."""
    def need(holds, problem: str) -> None:
        if not holds:
            raise SystemExit(f"::error::{INDEX}: {problem}")

    need(len(data) <= MAX_INDEX, f"{len(data)} bytes, above the readers' limit of {MAX_INDEX}")
    try:
        document = json.loads(data.decode())
    except ValueError as error:
        raise SystemExit(f"::error::{INDEX} is not JSON: {error}")
    wrong = misfit(document, DOCUMENT)
    need(not wrong, f"{wrong} is not what schema 1 allows")
    need(canonical(document) == data, "not in canonical form")
    lines, sdks, launcher = document["lines"], document["sdks"], document["launcher"]
    games = [line["game"] for line in lines]
    need(games == sorted(set(games), key=numbers, reverse=True), "lines are not newest first")
    need(len(lines) <= LINES and (not document["older_lines"] or len(lines) == LINES), "lines break retention")
    tags, used = [], {}
    for line in lines:
        need(any(line[channel]["builds"] for channel in CHANNELS), f"line {line['game']} has no build")
        for channel in CHANNELS:
            builds, where = line[channel]["builds"], f"{line['game']} {channel}"
            need(line[channel]["latest"] == (builds[0]["tag"] if builds else None), f"{where}: wrong latest")
            need(len(builds) <= BUILDS and (not line[channel]["older"] or len(builds) == BUILDS),
                 f"{where} breaks retention")
            need(builds == newest_first(channel, builds), f"{where} is not newest first")
            for build in builds:
                need(_names_agree(channel, line["game"], build), f"{build['tag']}: its names disagree")
                need(build["release"] or line["game"] == LEGACY_LINE, f"{build['tag']}: no sunrise-release.json")
                need(("sdk.json" in build["assets"]) == (build["sdk"] is not None), f"{build['tag']}: wrong sdk")
                tags.append(build["tag"])
                used.setdefault(build["commit"], set()).add(line["game"])
    need(sdks == sorted(sdks, key=lambda s: (s["published"], s["commit"]), reverse=True), "sdks are not newest first")
    spare = collections.Counter(sdk["game"] for sdk in sdks if sdk["commit"] not in used)
    need(all(number <= SDKS for number in spare.values()), "sdks break retention")
    for sdk in sdks:
        need(sdk["game"] in games and used.get(sdk["commit"], {sdk["game"]}) == {sdk["game"]},
             f"sdk-{sdk['commit']}: wrong line")
        tags.append(f"sdk-{sdk['commit']}")
    releases = launcher["releases"]
    need(launcher["latest"] == (releases[0]["version"] if releases else None), "launcher: wrong latest")
    need(len(releases) <= LAUNCHERS and (not launcher["older"] or len(releases) == LAUNCHERS),
         "launcher breaks retention")
    need(releases == sorted(releases, key=lambda r: numbers(r["version"]), reverse=True), "launcher: not newest first")
    for release in releases:
        need(release["tag"] == f"launcher@{release['version']}"
             and (release["mirror"] or {"tag": f"v{release['version']}"})["tag"] == f"v{release['version']}",
             f"{release['tag']}: its names disagree")
        tags.append(release["tag"])
    withheld = document["withheld"]
    need(len(withheld) <= WITHHELD and (not document["withheld_more"] or len(withheld) == WITHHELD),
         "withheld is over its limit")
    tags += [entry["tag"] for entry in withheld]
    need(len(tags) == len(set(tags)), "a tag is listed twice")
    return document


def repository_tools():
    """nightly.py and release_train.py, for the commands that run from a whole checkout."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from tools import release_train
    from tools.ci import nightly
    return nightly, release_train


def openssl(*arguments: str, **options) -> subprocess.CompletedProcess:
    """Runs OpenSSL with PATH alone, so it inherits no token or key of the job."""
    return subprocess.run(["openssl", *arguments], capture_output=True,
                          env={"PATH": os.environ.get("PATH", os.defpath)}, **options)


def _sign(data: bytes, key: bytes, name: str) -> str:
    """One signature line. The key reaches OpenSSL through a pipe: never a file, an argument or output."""
    with tempfile.TemporaryDirectory() as directory:
        message = Path(directory) / "message"
        message.write_bytes(PREFIX + data)
        reader, writer = os.pipe()
        try:
            with os.fdopen(writer, "wb") as pipe:
                pipe.write(key)
            done = openssl("pkeyutl", "-sign", "-rawin", "-inkey", f"/dev/fd/{reader}", "-keyform", "DER",
                           "-in", str(message), pass_fds=(reader,))
        finally:
            os.close(reader)
    if done.returncode or len(done.stdout) != 64:
        raise SystemExit(f"::error::OpenSSL made no Ed25519 signature with {name}")
    return base64.b64encode(done.stdout).decode()


def sign(file: Path, ephemeral: bool = False) -> None:
    data = file.read_bytes()
    validate(data)
    signature = file.with_name(file.name + ".sig")
    signature.unlink(missing_ok=True)
    keys = {}
    if ephemeral:
        key = openssl("genpkey", "-algorithm", "ed25519", "-outform", "DER", check=True).stdout
        public = openssl("pkey", "-inform", "DER", "-pubout", "-outform", "DER", input=key, check=True).stdout[-32:]
        file.with_name("ephemeral.pub").write_text(base64.b64encode(public).decode() + "\n")
        keys["the throwaway key"] = key
    else:
        for name in KEY_NAMES:
            if text := "".join(os.environ.get(name, "").split()):
                try:
                    keys[name] = base64.b64decode(text, validate=True)
                except ValueError:
                    keys[name] = b""
                if not 0 < len(keys[name]) < 4096:
                    raise SystemExit(f"::error::{name} is not a base64 PKCS#8 key")
    if not keys:
        raise SystemExit(f"::error::no signing key: set {' or '.join(KEY_NAMES)}, or pass --ephemeral")
    signature.write_text("".join(_sign(data, key, name) + "\n" for name, key in keys.items()))
    print(f"{file.name}: {len(data)} bytes, signed with {len(keys)} key(s)")


def verifying_lines(message: bytes, signature: bytes, keys: list[str]) -> list[str]:
    """The lines of a `.sig` file that sign `message` under one of `keys`; a line that is no signature is skipped."""
    nightly, _ = repository_tools()
    good = []
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        (work / "message").write_bytes(message)
        for line in nightly.text_lines(signature.decode(errors="replace")):
            line = line.strip(nightly.RUST_WHITESPACE)
            decoded = nightly.canonical_base64(line)
            if decoded is None or len(decoded) != 64 or line in good:
                continue
            (work / "signature").write_bytes(decoded)
            for key in keys:
                (work / "key").write_bytes(nightly.ED25519_SPKI + base64.b64decode(key))
                if openssl("pkeyutl", "-verify", "-pubin", "-inkey", "key", "-keyform", "DER", "-rawin", "-in",
                           "message", "-sigfile", "signature", cwd=work).returncode == 0:
                    good.append(line)
                    break
    return good


def trusted_keys(key: str = "") -> list[str]:
    nightly, _ = repository_tools()
    keys = [key] if key else nightly.release_keys()
    if not keys or any(len(nightly.canonical_base64(key) or b"") != 32 for key in keys):
        raise SystemExit("::error::no Ed25519 public key to check with")
    return keys


def verify(file: Path, keys: list[str]) -> tuple[bytes, bytes, dict]:
    """The index, its signature and its document, once a reader holding `keys` would take them."""
    data, signature = file.read_bytes(), file.with_name(file.name + ".sig").read_bytes()
    if len(signature) > MAX_SIGNATURE or not verifying_lines(PREFIX + data, signature, keys):
        raise SystemExit(f"::error::{file.name} is not signed as a release index by a trusted key")
    return data, signature, validate(data)


def download(url: str, limit: int) -> bytes:
    """One anonymous GET, stopped one byte past `limit`."""
    request = urllib.request.Request(url, headers={"User-Agent": "sunrise-release-index"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            data, length = response.read(limit + 1), response.headers.get("Content-Length")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise Missing(f"::error::{url} does not exist")
        raise
    if length and len(data) < min(int(length), limit + 1):
        raise OSError(f"{len(data)} of {length} bytes")
    return data


def fetch(tag: str, name: str, limit: int, digest: str = "", tries: int = TRIES,
          repository: str = REPOSITORY) -> bytes:
    """A release asset from its public address, with the listing's `digest` when given; persistent failure exits."""
    quote = urllib.parse.quote
    url = f"https://github.com/{repository}/releases/download/{quote(tag, safe='@')}/{quote(name, safe='')}"
    problem = None
    for attempt in range(tries):
        time.sleep(2 * attempt)
        try:
            data = download(url, limit)
        except Missing as error:
            problem = error
        except (OSError, http.client.HTTPException) as error:
            problem = SystemExit(f"::error::{url}: {error}")
        else:
            if not digest or f"sha256:{hashlib.sha256(data).hexdigest()}" == digest:
                return data
            problem = SystemExit(f"::error::{url} has other bytes than GitHub lists: a release is changing")
    raise problem


def read_live(keys: list[str]) -> tuple[bytes, list[str], dict, bool] | None:
    """The live index, its verifying signature lines, its document and whether both files have their own names; None
    when there is none that verifies. An interrupted swap can leave either under its temporary name."""
    data, settled = None, True
    for name in (INDEX, INDEX + ".next"):
        try:
            data, settled = fetch(TAG, name, MAX_INDEX), name == INDEX
            break
        except Missing:
            continue
    if data is None:
        print("::notice::no release index is published yet")
        return None
    for name in (SIGNATURE, SIGNATURE + ".next"):
        try:
            lines = verifying_lines(PREFIX + data, fetch(TAG, name, MAX_SIGNATURE), keys)
        except Missing:
            continue
        if lines:
            try:
                document = json.loads(data)
                if type(document["serial"]) is int:
                    return data, lines, document, settled and name == SIGNATURE
            except (ValueError, KeyError, TypeError):
                pass
    print("::warning::the live release index does not verify: it will be replaced")
    return None


def confirm_removals(live: dict, listed: set[str], mirrored: set[str]) -> None:
    """Stops the build when a listing lacks a release of the live index that is still public: GitHub's list was
    stale or shifted between two pages, and the index would drop a live release or a launcher's mirror."""
    tags = [entry["tag"] for line in live["lines"] for channel in CHANNELS for entry in line[channel]["builds"]]
    tags += [f"sdk-{sdk['commit']}" for sdk in live["sdks"]] + [r["tag"] for r in live["launcher"]["releases"]]
    mirrors = [release["mirror"]["tag"] for release in live["launcher"]["releases"] if release["mirror"]]
    lacking = [(REPOSITORY, tag) for tag in tags if tag not in listed]
    lacking += [(LAUNCHER_REPOSITORY, tag) for tag in mirrors if tag not in mirrored]
    for repository, tag in lacking:
        try:
            fetch(tag, "SHA256SUMS", MAX_SUMS, repository=repository)
        except Missing:
            print(f"::notice::{repository}'s {tag} is no longer public")
        else:
            raise SystemExit(f"::error::GitHub's list lacks {repository}'s {tag}, still public: nothing is published")


class Catalog:
    """The public releases, checked as the launcher checks them."""

    def __init__(self, releases: list[dict], mirrors: list[dict], keys: list[str], pool: ThreadPoolExecutor):
        self.nightly, self.train = repository_tools()
        self.releases = {r["tag_name"]: r for r in releases if not r["draft"] and r["tag_name"] != TAG}
        self.mirrors = {r["tag_name"]: r for r in mirrors if not r["draft"]}
        self.keys, self.pool, self.withheld = keys, pool, []

    def asset(self, tag: str, name: str, missing: str, limit: int) -> bytes:
        asset = next((a for a in self.releases[tag]["assets"] if a["name"] == name and a["state"] == "uploaded"), None)
        if asset is None or not asset.get("digest"):
            raise Withheld(missing, f"{name} is missing")
        if asset["size"] > limit:
            raise Withheld("bad-metadata", f"{name} has {asset['size']} bytes")
        return fetch(tag, name, limit, asset["digest"])

    def signed(self, tag: str, signer: str, signature: str) -> tuple[dict, dict]:
        """The SHA-256 of each file in the release's SHA256SUMS, once it is signed for `signer` and every file is
        live, and the entry's fields that follow from it."""
        sums = self.asset(tag, "SHA256SUMS", "asset-mismatch", MAX_SUMS)
        lines = self.asset(tag, signature, "bad-signature", MAX_SIGNATURE)
        if not verifying_lines(f"horizon release {signer}\n".encode() + sums, lines, self.keys):
            raise Withheld("bad-signature", f"{signature} does not sign SHA256SUMS for {signer}")
        try:
            rows = self.nightly.sums_rows(tag, sums)
        except SystemExit as error:
            raise Withheld("bad-metadata", str(error).removeprefix("::error::"))
        live = {a["name"]: a for a in self.releases[tag]["assets"] if a["state"] == "uploaded"}
        for name, digest in rows:
            if live.get(name, {}).get("digest") != f"sha256:{digest}":
                raise Withheld("asset-mismatch", f"{name} is not live with its signed bytes")
        release = self.releases[tag]
        return dict(rows), {"id": release["id"], "published": release["published_at"],
                            "sums": hashlib.sha256(sums).hexdigest(),
                            "assets": {name: live[name]["size"] for name, _ in rows}}

    def signed_json(self, tag: str, name: str, limit: int) -> dict:
        try:
            document = json.loads(self.asset(tag, name, "asset-mismatch", limit))
        except ValueError:
            document = None
        if type(document) is not dict:
            raise Withheld("bad-metadata", f"{name} is not a JSON object")
        return document

    @staticmethod
    def fitting(entry: dict, rule: dict) -> dict:
        if wrong := misfit(entry, rule, "the release"):
            raise Withheld("bad-metadata", f"{wrong} is malformed")
        return entry

    def lines(self) -> dict[str, dict[str, list[dict]]]:
        """Every game release by line and channel, newest first, as its tag and title name it: nothing downloaded."""
        found: dict = collections.defaultdict(lambda: {channel: [] for channel in CHANNELS})
        for tag, release in self.releases.items():
            title, commit = release["name"] or "", release["target_commitish"]
            entry = {"tag": tag, "build": tag, "title": title, "commit": commit, "published": release["published_at"]}
            if stable := self.train.stable_version(tag):
                found[stable[0]]["stable"].append({**entry, "title": f"Sunrise {tag}"})
            elif dev := self.train.DEV_TAG_RE.fullmatch(tag):
                found[dev[1] or LEGACY_LINE]["dev"].append(entry)
            elif match := self.train.NIGHTLY_DATED_RE.fullmatch(tag) or self.train.NIGHTLY_ROLLING_RE.fullmatch(tag):
                game, date = match[1], match[2] if match.re is self.train.NIGHTLY_DATED_RE else None
                titled = self.nightly.TITLE_DATE.match(title)
                date = date or (titled[2] if titled else release["published_at"][:10])
                entry["build"] = self.train.build_tag("nightly", date, commit, target=game or LEGACY_LINE,
                                                      versioned=game is not None)
                found[game or LEGACY_LINE]["nightly"].append(entry)
        return {game: {channel: newest_first(channel, builds) for channel, builds in channels.items()}
                for game, channels in sorted(found.items(), key=lambda item: numbers(item[0]), reverse=True)}

    def build(self, game: str, channel: str, entry: dict) -> dict:
        tag, commit = entry["tag"], entry["commit"]
        versioned = tag.startswith(f"{channel}-{game}")
        if self.releases[tag]["prerelease"] is not (channel != "stable"):
            raise Withheld("bad-metadata", "its pre-release flag does not fit its channel")
        if channel != "stable":
            if not COMMIT.fullmatch(commit):
                raise Withheld("bad-metadata", f"target_commitish is {commit!r}, not a commit")
            date = DAY.search(entry["build"])[0]
            names = [make(channel, date, commit, target=game, versioned=versioned)
                     for make in (self.train.build_tag, self.train.build_title)]
            if not day(date) or [entry["build"], entry["title"]] != names:
                raise Withheld("bad-metadata", f"tag, title {entry['title']!r} and commit {commit} disagree")
        signature = "SHA256SUMS.sig" if channel == "stable" else "SHA256SUMS.v2.sig"
        rows, fields = self.signed(tag, entry["build"], signature)
        facts = None
        if "sunrise-release.json" in rows:
            signed = self.signed_json(tag, "sunrise-release.json", MAX_RELEASE_FILE)
            # A Stable is created from its tag, and GitHub then gives the default branch as its target.
            if channel == "stable" and not COMMIT.fullmatch(commit):
                commit = signed.get("commit")
            expected = {"channel": channel, "build": entry["build"], "commit": commit, "version_id": game}
            if wrong := [name for name in expected if signed.get(name) != expected[name]]:
                raise Withheld("bad-metadata", f"sunrise-release.json has another {', '.join(wrong)}")
            facts = {name: signed.get(name) for name in RELEASE}
        elif game != LEGACY_LINE or versioned:
            raise Withheld("bad-metadata", "SHA256SUMS lists no sunrise-release.json")
        return self.fitting({**entry, **fields, "commit": commit, "release": facts, "sdk": rows.get("sdk.json")}, BUILD)

    def sdk(self, tag: str, used: dict[str, set[str]]) -> dict:
        commit = tag.removeprefix("sdk-")
        rows, fields = self.signed(tag, tag, "SHA256SUMS.sig")
        if "sdk.json" not in rows:
            raise Withheld("bad-metadata", "SHA256SUMS lists no sdk.json")
        index = self.signed_json(tag, "sdk.json", MAX_SDK_INDEX)
        try:
            build, archives = index["build"], {name: asset["sha256"] for name, asset in index["assets"].items()}
            entry = {"commit": build["commit"], "game": build["game"], "date": build["date"], "index": rows["sdk.json"],
                     "id": fields["id"], "published": fields["published"], "sums": fields["sums"],
                     "content_api": index["content_api"],
                     "package_format": index["package_format"], "rust": index["toolchain"]["rust"]}
        except (KeyError, TypeError, AttributeError) as error:
            raise Withheld("bad-metadata", f"sdk.json is not an SDK index: {error!r}")
        if not commit == entry["commit"] == self.releases[tag]["target_commitish"]:
            raise Withheld("bad-metadata", f"sdk.json is for build {entry['commit']!r}")
        if unlisted := sorted(name for name, digest in archives.items() if rows.get(name) != digest):
            raise Withheld("bad-metadata", f"sdk.json and SHA256SUMS disagree on {', '.join(unlisted)}")
        targets = collections.defaultdict(list)
        for match in filter(None, map(SDK_ARCHIVE.fullmatch, sorted(archives))):
            targets[match[2]].append(match[1])
        self.fitting({**entry, "targets": dict(targets)}, SDK)
        if used.get(commit, {entry["game"]}) != {entry["game"]}:
            raise Withheld("bad-metadata", f"sdk.json is for {entry['game']}, its build for {', '.join(used[commit])}")
        return {**entry, "targets": dict(targets)}

    def launcher(self, tag: str) -> dict:
        version = tag.removeprefix("launcher@")
        rows, fields = self.signed(tag, tag, "SHA256SUMS.sig")
        mirror = self.mirrors.get(f"v{version}")
        if mirror is not None:
            live = {a["name"]: a.get("digest") for a in mirror["assets"] if a["state"] == "uploaded"}
            wrong = [name for name, digest in {**rows, "SHA256SUMS": fields["sums"]}.items()
                     if live.get(name) != f"sha256:{digest}"]
            if wrong:
                raise Withheld("mirror-mismatch", f"{LAUNCHER_REPOSITORY} v{version} differs in {', '.join(wrong)}")
            mirror = {"repository": LAUNCHER_REPOSITORY, "tag": f"v{version}"}
        return self.fitting({"version": version, "tag": tag, "mirror": mirror, **fields}, LAUNCHER)

    def checked(self, check, tags: list[str]) -> list[dict | None]:
        """`check` of each tag, in parallel; None for a release that is withheld, once reported."""
        def one(tag):
            try:
                return check(tag)
            except Withheld as error:
                return error
        entries = []
        for tag, entry in zip(tags, self.pool.map(one, tags)):
            if isinstance(entry, Withheld):
                print(f"::warning::{tag} is withheld ({entry.reason}): {entry}")
                self.withheld.append({"tag": tag, "reason": entry.reason})
                entry = None
            entries.append(entry)
        return entries

    def newest(self, check, tags: list[str], keep: int) -> tuple[list[dict], int]:
        """The first `keep` tags that pass, and how many older ones that leaves; a withheld one yields its place."""
        kept: list[dict] = []
        while tags and len(kept) < keep:
            batch, tags = tags[:keep - len(kept)], tags[keep - len(kept):]
            kept += filter(None, self.checked(check, batch))
        return kept, len(tags)

    def sdks(self, games: list[str], used: dict[str, set[str]]) -> tuple[list[dict], int]:
        """The newest SDKs of each listed line and those of the listed builds. Only sdk.json names an SDK's line, so
        this reads them newest first until every line has its share or SDK_SCAN are read, then only the listed
        builds'."""
        queue = sorted((tag for tag in self.releases if re.fullmatch(f"sdk-{COMMIT.pattern}", tag)),
                       key=lambda tag: (self.releases[tag]["published_at"], tag), reverse=True)
        kept, older, share, scanned = [], 0, collections.Counter(), 0
        while queue:
            if scanned >= SDK_SCAN or all(share[game] >= SDKS for game in games):
                needed = [tag for tag in queue if tag.removeprefix("sdk-") in used]
                older, queue = older + len(queue) - len(needed), needed
            batch, queue = queue[:WORKERS], queue[WORKERS:]
            scanned += len(batch)
            for entry in filter(None, self.checked(lambda tag: self.sdk(tag, used), batch)):
                if entry["commit"] in used or (entry["game"] in games and share[entry["game"]] < SDKS):
                    kept.append(entry)
                    share[entry["game"]] += 1
                else:
                    older += 1
        return kept, older

    def document(self, serial: int, now: dt.datetime) -> dict:
        lines, found = [], self.lines()
        while found and len(lines) < LINES:
            game = next(iter(found))
            line: dict = {"game": game}
            for channel, entries in found.pop(game).items():
                named = {entry["tag"]: entry for entry in entries}
                builds, older = self.newest(lambda tag: self.build(game, channel, named[tag]), list(named), BUILDS)
                builds = newest_first(channel, builds)
                line[channel] = {"latest": builds[0]["tag"] if builds else None, "older": older, "builds": builds}
            if any(line[channel]["builds"] for channel in CHANNELS):
                lines.append(line)
        used: dict[str, set[str]] = collections.defaultdict(set)
        for line in lines:
            for build in (build for channel in CHANNELS for build in line[channel]["builds"]):
                used[build["commit"]].add(line["game"])
        sdks, older_sdks = self.sdks([line["game"] for line in lines], dict(used))
        versions = sorted((tag for tag in self.releases if re.fullmatch(f"launcher@{SEMVER.pattern}", tag)),
                          key=lambda tag: numbers(tag.removeprefix("launcher@")), reverse=True)
        launchers, older = self.newest(self.launcher, versions, LAUNCHERS)
        if not lines and not launchers:
            raise SystemExit("::error::no game or launcher release could be listed: refusing an empty index")
        withheld = sorted(self.withheld, reverse=True,
                          key=lambda entry: (self.releases[entry["tag"]]["published_at"], entry["tag"]))
        return {"kind": KIND, "schema": 1, "repository": REPOSITORY, "serial": serial,
                "generated": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "lines": lines, "older_lines": len(found),
                "sdks": sdks, "older_sdks": older_sdks,
                "launcher": {"latest": launchers[0]["version"] if launchers else None, "older": older,
                             "releases": launchers},
                "withheld": withheld[:WITHHELD], "withheld_more": len(withheld[WITHHELD:])}


def list_releases(repository: str) -> list[dict]:
    _, train = repository_tools()
    pages = train.gh_json("api", "--paginate", f"repos/{repository}/releases?per_page=100")
    if not pages or not all(isinstance(page, list) for page in pages):
        raise SystemExit(f"::error::GitHub listed no releases of {repository}")
    return [release for page in pages for release in page]


def output(**values: bool) -> None:
    text = "".join(f"{name}={str(value).lower()}\n" for name, value in values.items())
    print(text, end="")
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a") as file:
            file.write(text)


def build(folder: Path) -> None:
    keys = trusted_keys()
    live = read_live(keys)
    now = dt.datetime.now(dt.timezone.utc)
    serial = max(live[2]["serial"] + 1 if live else 0, int(now.timestamp()))
    with ThreadPoolExecutor(WORKERS) as pool:
        catalog = Catalog(list_releases(REPOSITORY), list_releases(LAUNCHER_REPOSITORY), keys, pool)
        if live:
            confirm_removals(live[2], set(catalog.releases), set(catalog.mirrors))
        document = catalog.document(serial, now)
    data = canonical(document)
    validate(data)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / INDEX).write_bytes(data)
    for line in document["lines"]:
        print(f"{line['game']}: " + ", ".join(f"{len(line[c]['builds'])} {c} (+{line[c]['older']})" for c in CHANNELS))
    launcher = document["launcher"]
    print(f"{len(document['sdks'])} sdks (+{document['older_sdks']}), {len(launcher['releases'])} launchers "
          f"(+{launcher['older']}), {len(catalog.withheld)} withheld, {len(data)} bytes")
    volatile = {"serial": serial, "generated": document["generated"]}
    output(changed=live is None or not live[3] or {**live[2], **volatile} != document)


class IndexRelease:
    """The live release `release-index`, through the API."""

    def __init__(self):
        self.nightly, _ = repository_tools()

    def get(self) -> dict | None:
        try:
            return json.loads(self.nightly.gh("api", f"repos/{REPOSITORY}/releases/tags/{TAG}"))
        except SystemExit as error:
            if "HTTP 404" in str(error):
                return None
            raise

    def create(self) -> None:
        commit = os.environ.get("GITHUB_SHA", "")
        if not COMMIT.fullmatch(commit):
            raise SystemExit("::error::GITHUB_SHA names no commit to tag release-index at")
        self.nightly.gh("api", "-X", "POST", f"repos/{REPOSITORY}/releases", "-f", f"tag_name={TAG}", "-f",
                        f"target_commitish={commit}", "-f", "name=Release index", "-f",
                        "body=The signed list of Sunrise's releases, which the launcher and playsunrise.net read. "
                        "There is nothing here to install.", "-F", "prerelease=true", "-f", "make_latest=false")

    def upload(self, name: str, data: bytes) -> None:
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / name
            file.write_bytes(data)
            self.nightly._upload_asset(self.nightly._upload_url(REPOSITORY, self.get()["id"], name), file,
                                       os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "")

    def delete(self, asset: int) -> None:
        self.nightly.gh("api", "-X", "DELETE", f"repos/{REPOSITORY}/releases/assets/{asset}")

    def rename(self, asset: int, name: str) -> None:
        self.nightly.gh("api", "-X", "PATCH", f"repos/{REPOSITORY}/releases/assets/{asset}", "-f", f"name={name}")


def swap(release, name: str, data: bytes) -> None:
    """Replaces the asset `name`: absent only between the old one's removal and the new one's rename. Every step is
    retried from what GitHub then lists, since a call can take effect and still answer an error, or show late."""
    def holds(asset: dict | None) -> bool:
        return asset is not None and (asset["state"], asset["size"], asset.get("digest")) == (
            "uploaded", len(data), f"sha256:{hashlib.sha256(data).hexdigest()}")

    following, problem = name + ".next", None
    for attempt in range(SWAP_TRIES):
        time.sleep(min(2 * attempt, 20))
        try:
            if (current := release.get()) is None:
                raise SystemExit(f"::error::the release {TAG} is not there")
            live = {asset["name"]: asset for asset in current["assets"]}
            if holds(live.get(name)):
                return
            if not holds(live.get(following)):
                if following in live:
                    release.delete(live[following]["id"])
                release.upload(following, data)
                live = {asset["name"]: asset for asset in release.get()["assets"]}
                if not holds(live.get(following)):
                    raise SystemExit(f"::error::GitHub does not list {following} with the uploaded bytes")
            if name in live:
                release.delete(live[name]["id"])
            return release.rename(live[following]["id"], name)
        except SystemExit as error:
            problem = error
            print(f"::notice::{name}, try {attempt + 1}: {str(error).removeprefix('::error::')}")
    raise SystemExit(f"::error::{name} was not replaced: run publish again ({problem})")


def publish(file: Path, release=None) -> None:
    keys, release = trusted_keys(), release or IndexRelease()
    data, signature, document = verify(file, keys)
    live = read_live(keys)
    # The same index again finishes its own interrupted swap.
    if live and live[2]["serial"] >= document["serial"] and live[0] != data:
        raise SystemExit(f"::error::refused: the live index has serial {live[2]['serial']}, not below this one's "
                         f"{document['serial']}")
    # The signature goes first and keeps the live index's lines, so both indexes verify during the swap.
    lines = signature.decode().split()
    signature = "".join(f"{line}\n" for line in dict.fromkeys(lines + (live[1] if live else []))).encode()
    if release.get() is None:
        release.create()
    swap(release, SIGNATURE, signature)
    swap(release, INDEX, data)
    for attempt in range(5):
        time.sleep(2 * attempt)
        try:
            if (fetch(TAG, INDEX, MAX_INDEX, tries=1) == data
                    and fetch(TAG, SIGNATURE, MAX_SIGNATURE, tries=1) == signature):
                print(f"published release index {document['serial']} ({len(data)} bytes)")
                return
        except SystemExit as error:
            print(f"::notice::{str(error).removeprefix('::error::')}")
    raise SystemExit("::error::the published index can't be read back from its public address")


def authorize() -> None:
    event, ref, repository = (os.environ.get(name, "") for name in ("EVENT", "GITHUB_REF", "GITHUB_REPOSITORY"))
    if repository != REPOSITORY or ref != "refs/heads/main":
        raise SystemExit(f"::error::refused: the release index runs only on {REPOSITORY}'s main, not on "
                         f"{repository} {ref}")
    if event not in ("repository_dispatch", "schedule", "workflow_dispatch"):
        raise SystemExit(f"::error::refused: the release index does not run on {event!r}")
    flags = {name: os.environ.get(name, "") for name in ("ALLOW_PAUSED", "DRY_RUN")}
    for name, value in flags.items():
        if value not in ("true", "false", ""):
            raise SystemExit(f"::error::refused: {name} is true or false, not {value!r}")
    dry = flags["DRY_RUN"] == "true"
    paused = os.environ.get("RELEASES_PAUSED") == "1" and flags["ALLOW_PAUSED"] != "true"
    if paused and not dry:
        if event == "workflow_dispatch":
            raise SystemExit("::error::refused: RELEASES_PAUSED=1 (allow_paused publishes anyway)")
        print("::warning::RELEASES_PAUSED=1: the release index is not refreshed")
    output(run=dry or not paused, publish=not dry and not paused)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("authorize")
    commands.add_parser("build").add_argument("folder", type=Path)
    signing = commands.add_parser("sign")
    signing.add_argument("file", type=Path)
    signing.add_argument("--ephemeral", action="store_true")
    checking = commands.add_parser("verify")
    checking.add_argument("file", type=Path)
    checking.add_argument("--key", default="")
    commands.add_parser("publish").add_argument("file", type=Path)
    args = parser.parse_args(argv)
    if args.command == "authorize":
        authorize()
    elif args.command == "build":
        build(args.folder)
    elif args.command == "sign":
        sign(args.file, args.ephemeral)
    elif args.command == "verify":
        document = verify(args.file, trusted_keys(args.key))[2]
        print(f"{args.file.name}: serial {document['serial']}, signed and valid")
    else:
        publish(args.file)


if __name__ == "__main__":
    main()
