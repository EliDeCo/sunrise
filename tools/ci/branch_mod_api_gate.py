"""Branch-level mod-API gate for PRs targeting dev/*, nightly/*, and release/*."""

from __future__ import annotations

import argparse, hashlib, hmac, json, os, re, subprocess, sys, urllib.error, urllib.parse, urllib.request
from pathlib import Path
from typing import TypeGuard

COUNCIL_PATH = ".github/council.txt"
PROTECTED_PREFIXES = ("dev/", "nightly/", "release/")
VALID_VERDICTS = frozenset({"identical", "advisory", "additive", "conditional", "breaking"})
NON_BREAKING_VERDICTS = frozenset({"identical", "advisory", "additive"})
BREAKING_CLASSES = frozenset({"breaking", "conditional"})
_CLASS_RANK = {"advisory": 0, "additive": 1, "conditional": 2, "breaking": 3}
_VALID_CHANGE_KINDS = frozenset({"added", "removed", "changed"})
_DECISIVE_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PR_RE = re.compile(r"^[1-9][0-9]{0,6}$")
_USER_ID_RE = re.compile(r"^[1-9][0-9]{0,11}$")
_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_LINK_SEG_RE = re.compile(r'^<([^><\s\r\n]+)>((?:[ \t]*;[ \t]*[A-Za-z0-9_*.-]+=(?:"[^"\\]*(?:\\.[^"\\]*)*"|[^\s,;"<>]+))*)$')
_LINK_PARAM_RE = re.compile(r'[ \t]*;[ \t]*([A-Za-z0-9_*.-]+)=(?:"([^"\\]*(?:\\.[^"\\]*)*)"|([^\s,;"<>]+))')
_ROOT = Path(__file__).resolve().parents[2]


class ApiError(RuntimeError):
    """Raised when a GitHub API request fails or returns untrusted data."""


def _has_ctl(value: str) -> bool:
    return "\0" in value or "\r" in value or "\n" in value

def is_protected_mod_api_branch(base_ref: str | None) -> bool:
    if not isinstance(base_ref, str) or not base_ref or _has_ctl(base_ref):
        return False
    branch = base_ref.removeprefix("refs/heads/")
    return not branch.startswith("refs/") and any(branch.startswith(p) and len(branch) > len(p) for p in PROTECTED_PREFIXES)

def is_sha(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and value != "0" * 40 and _SHA_RE.fullmatch(value) is not None

def is_pr_number(value: object) -> bool:
    return isinstance(value, str) and _PR_RE.fullmatch(value) is not None

def _check_repo_and_pr(repository: str, pr_number: str) -> str:
    if not isinstance(repository, str) or not _REPO_RE.fullmatch(repository):
        return f"invalid repository name: {repository!r}"
    return "" if is_pr_number(pr_number) else f"invalid pull request number: {pr_number!r}"

def parse_council_ids(text: str) -> frozenset[int]:
    return frozenset(
        int(w[0]) for raw in text.splitlines()
        if len(w := raw.split("#", 1)[0].split()) == 2 and _USER_ID_RE.fullmatch(w[0]) and _LOGIN_RE.fullmatch(w[1])
    )


def owner_ids_for_base(base_sha: str, git_text) -> tuple[frozenset[int], str]:
    if not is_sha(base_sha):
        return frozenset(), f"invalid base commit SHA: {base_sha!r}"
    try:
        text = git_text("show", f"{base_sha}:{COUNCIL_PATH}")
    except (OSError, subprocess.CalledProcessError) as error:
        return frozenset(), f"could not read {COUNCIL_PATH} from base {base_sha[:12]}: {error}"
    if not isinstance(text, str):
        return frozenset(), f"invalid {COUNCIL_PATH} content from base {base_sha[:12]}"
    ids = parse_council_ids(text)
    return (ids, "") if ids else (frozenset(), f"no org-owner IDs found in {base_sha[:12]}:{COUNCIL_PATH}")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def read_diff_verdict(diff_path: Path, *, expected_old_hash: str | None = None,
                      expected_new_hash: str | None = None) -> tuple[str | None, list[str], str]:
    path = Path(diff_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return None, [], f"could not read surface diff JSON {path.name}: {error}"
    if not isinstance(data, dict):
        return None, [], "surface diff JSON must be an object"
    for field, expected in (("old", expected_old_hash), ("new", expected_new_hash)):
        value = data.get(field)
        if not isinstance(value, str) or not value:
            return None, [], f"surface diff JSON must contain a non-empty string {field!r} hash"
        if expected is not None and value != expected:
            return None, [], f"surface diff {field!r} hash {value!r} does not match expected {expected!r}"
    verdict, changes = data.get("verdict"), data.get("changes")
    if not isinstance(verdict, str) or verdict not in VALID_VERDICTS:
        return None, [], f"invalid or missing surface diff verdict: {verdict!r}"
    if not isinstance(changes, list):
        return None, [], "surface diff JSON must contain a list of change objects"
    seen_ids: set[str] = set()
    breaking_ids: list[str] = []
    max_rank, max_class = -1, "identical"
    for item in changes:
        if not isinstance(item, dict):
            return None, [], "surface diff JSON must contain a list of change objects"
        cid, kind, cls = item.get("id"), item.get("kind"), item.get("class")
        if not isinstance(cid, str) or not cid:
            return None, [], "surface diff change entry must have a non-empty string 'id'"
        if cid in seen_ids:
            return None, [], f"duplicate change id in surface diff: {cid!r}"
        seen_ids.add(cid)
        if not isinstance(kind, str) or kind not in _VALID_CHANGE_KINDS:
            return None, [], f"invalid change kind for {cid!r}: {kind!r}"
        if not isinstance(cls, str) or cls not in _CLASS_RANK:
            return None, [], f"invalid change class for {cid!r}: {cls!r}"
        if _CLASS_RANK[cls] > max_rank:
            max_rank, max_class = _CLASS_RANK[cls], cls
        if cls in BREAKING_CLASSES:
            breaking_ids.append(cid)
    expected_verdict = "identical" if not changes else max_class
    if verdict != expected_verdict:
        return None, [], f"inconsistent surface diff: verdict {verdict!r} does not match expected {expected_verdict!r}"
    return verdict, breaking_ids, ""


def _split_link_segments(header: str) -> list[str]:
    segments, start = [], 0
    in_angle = in_quote = escape = False
    for idx, ch in enumerate(header):
        if in_quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_quote = False
        elif in_angle:
            if ch == ">":
                in_angle = False
            elif ch == "<":
                raise ApiError("malformed Link header: nested '<'")
        elif ch in "<>\"":
            if ch == ">":
                raise ApiError("malformed Link header: stray '>'")
            in_angle, in_quote = ch == "<", ch == '"'
        elif ch == ",":
            segments.append(header[start:idx])
            start = idx + 1
    if in_angle or in_quote:
        raise ApiError("malformed Link header: unclosed delimiter")
    return [*segments, header[start:]]


def _next_link(headers) -> str | None:
    if headers is None:
        return None
    values = (headers.get_all("Link") or []) if hasattr(headers, "get_all") else (
        [v for k, v in headers.items() if isinstance(k, str) and k.lower() == "link"] if isinstance(headers, dict) else []
    )
    next_url: str | None = None
    for header in values:
        if not isinstance(header, str):
            raise ApiError("malformed Link header")
        for raw_segment in _split_link_segments(header):
            match = _LINK_SEG_RE.fullmatch(raw_segment.strip(" \t"))
            if match is None:
                raise ApiError(f"malformed Link header segment: {raw_segment!r}")
            url, params = match.group(1), match.group(2)
            for param in _LINK_PARAM_RE.finditer(params):
                if param.group(1).lower() != "rel":
                    continue
                raw_rel = re.sub(r"\\(.)", r"\1", param.group(2)) if param.group(2) is not None else param.group(3)
                if "next" in raw_rel.lower().split():
                    if next_url is not None:
                        raise ApiError("multiple rel=next entries in Link header")
                    next_url = url
    return next_url


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, expected_origin: tuple[str, str]):
        self._expected_origin = expected_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlsplit(resolved)
        if (parsed.scheme, parsed.netloc) != self._expected_origin:
            raise ApiError(f"refusing cross-origin redirect to {resolved!r}")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def github_api_get(path: str, *, token: str, api_url: str = "https://api.github.com",
                   paginate: bool = False, timeout: int = 20, max_pages: int = 50) -> object:
    if not isinstance(token, str) or not token or _has_ctl(token):
        raise ApiError("missing or invalid GitHub API token")
    if not isinstance(api_url, str) or not api_url or _has_ctl(api_url):
        raise ApiError("invalid GitHub API URL")
    base = urllib.parse.urlsplit(api_url.rstrip("/"))
    if base.scheme != "https" and not (base.scheme == "http" and base.hostname in ("127.0.0.1", "localhost")):
        raise ApiError(f"refusing unsupported GitHub API URL: {api_url!r}")
    if not base.netloc or base.username or base.password or not isinstance(path, str) or not path or _has_ctl(path):
        raise ApiError(f"invalid GitHub API URL or request path: {api_url!r}")
    expected_origin = (base.scheme, base.netloc)
    url = f"{api_url.rstrip('/')}/{path.lstrip('/')}"
    parsed_initial = urllib.parse.urlsplit(url)
    if (parsed_initial.scheme, parsed_initial.netloc) != expected_origin:
        raise ApiError("GitHub API request path escaped expected origin")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "sunrise-mod-api-gate"}
    opener = urllib.request.build_opener(_SameOriginRedirect(expected_origin))

    def _fetch(target_url: str) -> tuple[object, object]:
        try:
            with opener.open(urllib.request.Request(target_url, headers=headers), timeout=timeout) as response:
                final = urllib.parse.urlsplit(response.geturl())
                if (final.scheme, final.netloc) != expected_origin:
                    raise ApiError("GitHub API response redirected off-origin")
                return json.loads(response.read().decode("utf-8")), response.headers
        except ApiError:
            raise
        except urllib.error.HTTPError as error:
            code, reason = error.code, error.reason
            error.close()
            raise ApiError(f"GitHub API HTTP {code}: {reason}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ApiError(f"GitHub API request failed: {error}") from None
        except (UnicodeDecodeError, ValueError) as error:
            raise ApiError(f"GitHub API returned malformed JSON: {error}") from None

    if not paginate:
        return _fetch(url)[0]
    if max_pages < 1:
        raise ApiError("max_pages must be positive")
    items, current = [], url
    for _ in range(max_pages):
        payload, resp_headers = _fetch(current)
        if not isinstance(payload, list):
            raise ApiError("expected JSON list from paginated GitHub API response")
        items.extend(payload)
        next_url = _next_link(resp_headers)
        if next_url is None:
            return items
        if _has_ctl(next_url):
            raise ApiError("invalid pagination Link URL")
        parsed_next = urllib.parse.urlsplit(next_url)
        if (parsed_next.scheme, parsed_next.netloc) != expected_origin:
            raise ApiError(f"refusing off-origin pagination URL: {next_url!r}")
        if parsed_next.path != parsed_initial.path:
            raise ApiError(f"refusing pagination URL with different path: {next_url!r}")
        current = next_url
    raise ApiError(f"GitHub API pagination exceeded {max_pages} pages")


def verify_owner_approval(repository: str, pr_number: str, head_sha: str,
                          owner_ids: frozenset[int], *, api_get) -> tuple[bool, str]:
    if err := _check_repo_and_pr(repository, pr_number):
        return False, err
    if not is_sha(head_sha):
        return False, f"invalid PR head commit SHA: {head_sha!r}"
    if not owner_ids or any(type(uid) is not int or uid <= 0 for uid in owner_ids):
        return False, "empty or invalid org-owner allowlist"
    reviews = api_get(f"repos/{repository}/pulls/{pr_number}/reviews?per_page=100", paginate=True)
    if not isinstance(reviews, list) or not all(isinstance(item, dict) for item in reviews):
        return False, "invalid GitHub reviews response: expected a list of objects"
    latest: dict[int, tuple[str, str, str]] = {}
    for review in reviews:
        state = review.get("state")
        if not isinstance(state, str) or not state:
            return False, "invalid review state record"
        user = review.get("user")
        if user is None:
            continue
        if not isinstance(user, dict) or type(uid := user.get("id")) is not int or uid <= 0:
            return False, "invalid review user record"
        if uid not in owner_ids or state not in _DECISIVE_STATES:
            continue
        commit_id = review.get("commit_id")
        if not is_sha(commit_id):
            return False, f"invalid or missing commit_id on org-owner {state} review"
        raw_login = user.get("login")
        latest[uid] = (state, commit_id, raw_login if isinstance(raw_login, str) and raw_login else f"id:{uid}")
    if blockers := sorted(login for st, c, login in latest.values() if st == "CHANGES_REQUESTED" and c == head_sha):
        return False, f"blocked by org-owner CHANGES_REQUESTED review on {head_sha[:12]} by {', '.join(blockers)}"
    if approvers := sorted(login for st, c, login in latest.values() if st == "APPROVED" and c == head_sha):
        return True, f"org-owner approval verified on {head_sha[:12]} by {', '.join(approvers)}"
    if stale := sorted(login for st, c, login in latest.values() if st == "APPROVED" and c != head_sha):
        return False, (f"no org-owner approval on {head_sha[:12]} (stale approval on older commit by "
                       f"{', '.join(stale)} — re-approve {head_sha[:12]}; a PR label or migration note is not sufficient)")
    return False, (f"no org-owner approval on {head_sha[:12]} (an org owner from {COUNCIL_PATH} "
                   "must approve this exact commit; a PR label or migration note is not sufficient)")


def _resolve_head_sha(event: str, pr_head_sha: str, merge_head_sha: str | None) -> tuple[str | None, str]:
    if event in {"pull_request", "pull_request_review"}:
        if not is_sha(pr_head_sha):
            return None, "missing or invalid PR head SHA"
        if merge_head_sha is not None and merge_head_sha != pr_head_sha:
            return None, "PR head SHA does not match the test merge commit's second parent"
        return pr_head_sha, ""
    if (pr_head_sha and not is_sha(pr_head_sha)) or (merge_head_sha is not None and not is_sha(merge_head_sha)):
        return None, "missing or invalid PR head SHA"
    if pr_head_sha and merge_head_sha is not None and pr_head_sha != merge_head_sha:
        return None, "PR head SHA does not match the test merge commit's second parent"
    head_sha = pr_head_sha or (merge_head_sha or "")
    return (head_sha, "") if is_sha(head_sha) else (None, "missing or invalid PR head SHA")


def enforce_branch_mod_api_gate(*, event: str, base_ref: str, pr_number: str, pr_head_sha: str,
                                merge_head_sha: str | None, base_sha: str, repository: str, token: str,
                                diff_path: Path, git_text, merge_base_sha: str | None = None,
                                expected_old_hash: str | None = None, expected_new_hash: str | None = None,
                                api_get=None, api_url: str = "https://api.github.com") -> tuple[int, str]:
    if not is_protected_mod_api_branch(base_ref):
        return 0, ""
    if not (event in {"pull_request", "pull_request_review"} or (event == "workflow_dispatch" and bool(pr_number))):
        return 0, ""
    fail_context = lambda reason: (1, f"Branch mod-API gate ({base_ref}): REFUSED — {reason}.\n")
    if not is_sha(base_sha):
        return fail_context(f"invalid base commit SHA {base_sha!r}")
    if merge_base_sha is not None and merge_base_sha != base_sha:
        return fail_context("base SHA does not match the test merge commit's first parent")
    head_sha, head_err = _resolve_head_sha(event, pr_head_sha, merge_head_sha)
    if head_sha is None:
        return fail_context(head_err)
    if err := _check_repo_and_pr(repository, pr_number):
        return fail_context(err)
    verdict, breaking_ids, diff_err = read_diff_verdict(
        diff_path, expected_old_hash=expected_old_hash, expected_new_hash=expected_new_hash)
    if verdict is None:
        return fail_context(diff_err)
    if verdict in NON_BREAKING_VERDICTS and not breaking_ids:
        return 0, f"Branch mod-API gate ({base_ref}): passed (verdict: {verdict}).\n"
    refuse = lambda reason: (1, f"Branch mod-API gate ({base_ref}): REFUSED breaking mod-API change ({verdict}) — {reason}.\n")
    if api_get is None:
        if not isinstance(token, str) or not token or _has_ctl(token):
            return refuse("missing or invalid GH_TOKEN for org-owner approval check")
        fetch_api = lambda path, *, paginate=False: github_api_get(path, token=token, api_url=api_url, paginate=paginate)
    else:
        fetch_api = api_get
    owner_ids, owner_err = owner_ids_for_base(base_sha, git_text)
    if not owner_ids:
        return refuse(owner_err)
    try:
        approved, detail = verify_owner_approval(repository, pr_number, head_sha, owner_ids, api_get=fetch_api)
    except ApiError as error:
        return refuse(f"GitHub API check failed: {error}")
    return (0, f"Branch mod-API gate ({base_ref}): breaking change ({verdict}) allowed — {detail}.\n") if approved else refuse(detail)


def resolve_pr(*, repository: str, pr_number: str, api_get, expected_base_ref: str | None = None,
               expected_base_sha: str | None = None,
               expected_head_sha: str | None = None) -> tuple[dict[str, str] | None, str]:
    if err := _check_repo_and_pr(repository, pr_number):
        return None, err
    try:
        data = api_get(f"repos/{repository}/pulls/{pr_number}", paginate=False)
    except ApiError as error:
        return None, f"GitHub API check failed: {error}"
    if not isinstance(data, dict) or data.get("state") != "open":
        return None, f"pull request #{pr_number} is not open or returned invalid metadata"
    base, head = data.get("base"), data.get("head")
    if not isinstance(base, dict) or not isinstance(head, dict):
        return None, "invalid pull request metadata: missing base or head"
    base_repo = base.get("repo")
    if not isinstance(base_repo, dict) or base_repo.get("full_name") != repository:
        return None, "pull request base repository does not match current repository"
    base_ref, base_sha, head_sha = base.get("ref"), base.get("sha"), head.get("sha")
    if not isinstance(base_ref, str) or not base_ref or _has_ctl(base_ref) or not is_sha(base_sha) or not is_sha(head_sha):
        return None, "invalid pull request base ref, base SHA, or head SHA"
    head_repo = head.get("repo")
    if head_repo is None:
        same_repo = False
    elif isinstance(head_repo, dict) and isinstance(head_repo.get("full_name"), str) and _REPO_RE.fullmatch(head_repo["full_name"]):
        same_repo = head_repo["full_name"] == repository
    else:
        return None, "invalid pull request head repository metadata"
    for label, actual, expected in (("base ref", base_ref, expected_base_ref),
                                    ("base SHA", base_sha, expected_base_sha),
                                    ("head SHA", head_sha, expected_head_sha)):
        if expected is not None and actual != expected:
            return None, f"live {label} {actual!r} does not match expected {expected!r}"
    outputs = {"active": "true" if is_protected_mod_api_branch(base_ref) else "false", "pr_number": pr_number,
               "base_ref": base_ref, "base_sha": base_sha, "head_sha": head_sha, "same_repo": "true" if same_repo else "false"}
    return (None, "resolved PR metadata contains disallowed control characters") if any(_has_ctl(v) for v in outputs.values()) else (outputs, "")


def verify_diff_sha256(diff_path: Path, expected_sha256: str) -> str:
    if not isinstance(expected_sha256, str) or _SHA256_RE.fullmatch(expected_sha256) is None:
        return f"invalid expected diff SHA-256 digest: {expected_sha256!r}"
    try:
        actual = hashlib.sha256(Path(diff_path).read_bytes()).hexdigest()
    except OSError as error:
        return f"could not read diff JSON for digest check: {error}"
    return "" if hmac.compare_digest(actual, expected_sha256) else f"diff JSON SHA-256 mismatch: expected {expected_sha256}, got {actual}"


def _git_text(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=_ROOT, check=True, capture_output=True, text=True).stdout

def _append_summary(text: str) -> None:
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(f"### Branch mod-API gate\n\n```text\n{text}```\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Branch-level mod-API gate CLI.")
    sub = parser.add_subparsers(dest="command", required=True)
    p_resolve = sub.add_parser("resolve-pr", help="Resolve and validate live PR metadata.")
    p_resolve.add_argument("--pr", required=True)
    for flag in ("--expected-base-ref", "--expected-base-sha", "--expected-head-sha"):
        p_resolve.add_argument(flag, default=None)
    p_check = sub.add_parser("check", help="Verify trusted diff digest and enforce branch mod-API gate.")
    for flag in ("--event", "--base-ref", "--pr", "--base-sha", "--head-sha", "--expected-diff-sha256"):
        p_check.add_argument(flag, required=True)
    p_check.add_argument("--diff-json", type=Path, required=True)
    for flag in ("--expected-old-hash", "--expected-new-hash"):
        p_check.add_argument(flag, default=None)
    for subparser in (p_resolve, p_check):
        subparser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
        subparser.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL") or "https://api.github.com")
    args, token = parser.parse_args(argv), os.environ.get("GH_TOKEN", "")
    if args.command == "resolve-pr":
        api = lambda path, *, paginate=False: github_api_get(path, token=token, api_url=args.api_url, paginate=paginate)
        outputs, err = resolve_pr(
            repository=args.repository, pr_number=args.pr, api_get=api, expected_base_ref=args.expected_base_ref,
            expected_base_sha=args.expected_base_sha, expected_head_sha=args.expected_head_sha)
        if outputs is None:
            print(f"::error::{err}", file=sys.stderr)
            return 1
        print("\n".join(f"{k}={v}" for k, v in outputs.items()))
        return 0
    if digest_err := verify_diff_sha256(args.diff_json, args.expected_diff_sha256):
        code, text = 1, f"Branch mod-API gate ({args.base_ref}): REFUSED — {digest_err}.\n"
    else:
        code, text = enforce_branch_mod_api_gate(
            event=args.event, base_ref=args.base_ref, pr_number=args.pr, pr_head_sha=args.head_sha,
            merge_head_sha=None, base_sha=args.base_sha, repository=args.repository, token=token,
            diff_path=args.diff_json, expected_old_hash=args.expected_old_hash, expected_new_hash=args.expected_new_hash,
            git_text=_git_text, api_url=args.api_url)
    if text:
        print(text, end="")
        _append_summary(text)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
