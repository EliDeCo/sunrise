"""Branch-level mod-API gate for PRs targeting dev/*, nightly/*, and release/*."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TypeGuard

_ROOT = str(Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from tools.ci import nightly_set

PROTECTED_PREFIXES = ("dev/", "nightly/", "release/")
VALID_VERDICTS = frozenset({"identical", "advisory", "additive", "conditional", "breaking"})
NON_BREAKING_VERDICTS = frozenset({"identical", "advisory", "additive"})
BREAKING_CLASSES = frozenset({"breaking", "conditional"})

_DECISIVE_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_PR_RE = re.compile(r"^[1-9][0-9]{0,6}$")
_LINK_RE = re.compile(r'<([^>\r\n]+)>((?:\s*;\s*[A-Za-z0-9_-]+=(?:"[^"]*"|[^\s,;"]+))*)')
_LINK_PARAM_RE = re.compile(r';\s*([A-Za-z0-9_-]+)=("([^"]*)"|([^\s,;"]+))')


class ApiError(RuntimeError):
    """Raised when a GitHub API request fails or returns untrusted data."""


def is_protected_mod_api_branch(base_ref: str | None) -> bool:
    if not isinstance(base_ref, str) or not base_ref:
        return False
    if "\0" in base_ref or any(ch.isspace() for ch in base_ref):
        return False
    branch = base_ref.removeprefix("refs/heads/")
    if branch.startswith("refs/"):
        return False
    return any(branch.startswith(prefix) and len(branch) > len(prefix) for prefix in PROTECTED_PREFIXES)


def is_sha(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and value != "0" * 40 and _SHA_RE.fullmatch(value) is not None


def is_pr_number(value: object) -> bool:
    return isinstance(value, str) and _PR_RE.fullmatch(value) is not None


def owner_ids_for_base(base_sha: str, git_text) -> tuple[frozenset[int], str]:
    if not is_sha(base_sha):
        return frozenset(), f"invalid base commit SHA: {base_sha!r}"
    # Read council membership strictly from the trusted target base, never from the PR head.
    try:
        text = git_text("show", f"{base_sha}:{nightly_set.COUNCIL}")
    except (OSError, subprocess.CalledProcessError) as error:
        return frozenset(), f"could not read {nightly_set.COUNCIL} from base {base_sha[:12]}: {error}"
    ids = set(nightly_set.read_council(text))
    if type(nightly_set.OWNER_ID) is int and nightly_set.OWNER_ID > 0:
        ids.add(nightly_set.OWNER_ID)
    if not ids:
        return frozenset(), f"no org-owner IDs found in {base_sha[:12]}:{nightly_set.COUNCIL}"
    return frozenset(ids), ""


def read_diff_verdict(diff_path: Path) -> tuple[str | None, list[str], str]:
    path = Path(diff_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return None, [], f"could not read surface diff JSON {path.name}: {error}"
    if not isinstance(data, dict):
        return None, [], "surface diff JSON must be an object"
    verdict = data.get("verdict")
    if not isinstance(verdict, str) or verdict not in VALID_VERDICTS:
        return None, [], f"invalid or missing surface diff verdict: {verdict!r}"
    changes = data.get("changes")
    if not isinstance(changes, list) or not all(isinstance(item, dict) for item in changes):
        return None, [], "surface diff JSON must contain a list of change objects"
    breaking_items = [item for item in changes if item.get("class") in BREAKING_CLASSES]
    breaking_ids = [item["id"] for item in breaking_items if isinstance(item.get("id"), str)]
    if verdict in NON_BREAKING_VERDICTS and breaking_items:
        return None, [], f"inconsistent surface diff: verdict {verdict!r} has breaking or conditional changes"
    return verdict, breaking_ids, ""


def _next_link(headers) -> str | None:
    values = headers.get_all("Link") if hasattr(headers, "get_all") else None
    for header in values or ():
        for match in _LINK_RE.finditer(header):
            url, params = match.group(1), match.group(2)
            for param in _LINK_PARAM_RE.finditer(params):
                if param.group(1).lower() == "rel":
                    raw = param.group(3) if param.group(3) is not None else param.group(4)
                    if "next" in raw.lower().split():
                        return url
    return None


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, expected_origin: tuple[str, str]):
        self._expected_origin = expected_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlsplit(resolved)
        if (parsed.scheme, parsed.netloc) != self._expected_origin:
            raise ApiError(f"refusing cross-origin redirect to {resolved!r}")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _has_ctl(value: str) -> bool:
    return "\r" in value or "\n" in value


def github_api_get(path: str, *, token: str, api_url: str = "https://api.github.com",
                   paginate: bool = False, timeout: int = 20, max_pages: int = 50) -> object:
    if not isinstance(token, str) or not token or _has_ctl(token):
        raise ApiError("missing or invalid GitHub API token")
    if not isinstance(api_url, str) or not api_url or _has_ctl(api_url):
        raise ApiError("invalid GitHub API URL")
    base = urllib.parse.urlsplit(api_url.rstrip("/"))
    if base.scheme != "https" and not (base.scheme == "http" and base.hostname in ("127.0.0.1", "localhost")):
        raise ApiError(f"refusing unsupported GitHub API URL: {api_url!r}")
    if not base.netloc or base.username or base.password:
        raise ApiError(f"invalid GitHub API URL: {api_url!r}")
    if not isinstance(path, str) or not path or _has_ctl(path):
        raise ApiError("invalid GitHub API request path")
    expected_origin = (base.scheme, base.netloc)
    url = f"{api_url.rstrip('/')}/{path.lstrip('/')}"
    parsed_initial = urllib.parse.urlsplit(url)
    if (parsed_initial.scheme, parsed_initial.netloc) != expected_origin:
        raise ApiError("GitHub API request path escaped expected origin")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "sunrise-mod-api-gate"}
    opener = urllib.request.build_opener(_SameOriginRedirect(expected_origin))

    def _fetch(target_url: str) -> tuple[object, object]:
        request = urllib.request.Request(target_url, headers=headers)
        try:
            with opener.open(request, timeout=timeout) as response:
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
    items: list[object] = []
    current = url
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
        current = next_url
    raise ApiError(f"GitHub API pagination exceeded {max_pages} pages")


def verify_owner_approval(repository: str, pr_number: str, head_sha: str,
                          owner_ids: frozenset[int], *, api_get) -> tuple[bool, str]:
    if not isinstance(repository, str) or not _REPO_RE.fullmatch(repository):
        return False, f"invalid repository name: {repository!r}"
    if not is_pr_number(pr_number):
        return False, f"invalid pull request number: {pr_number!r}"
    if not is_sha(head_sha):
        return False, f"invalid PR head commit SHA: {head_sha!r}"
    if not owner_ids or any(type(uid) is not int or uid <= 0 for uid in owner_ids):
        return False, "empty or invalid org-owner allowlist"
    reviews = api_get(f"repos/{repository}/pulls/{pr_number}/reviews?per_page=100", paginate=True)
    if not isinstance(reviews, list) or not all(isinstance(item, dict) for item in reviews):
        return False, "invalid GitHub reviews response: expected a list of objects"
    latest: dict[int, tuple[str, str, str]] = {}
    for review in reviews:
        user = review.get("user")
        if not isinstance(user, dict):
            continue
        uid = user.get("id")
        if type(uid) is not int or uid not in owner_ids:
            continue
        state = review.get("state")
        if not isinstance(state, str) or state not in _DECISIVE_STATES:
            continue
        commit_id = review.get("commit_id")
        commit = commit_id if isinstance(commit_id, str) else ""
        raw_login = user.get("login")
        login = raw_login if isinstance(raw_login, str) and raw_login else f"id:{uid}"
        latest[uid] = (state, commit, login)
    blockers = sorted(login for state, commit, login in latest.values()
                      if state == "CHANGES_REQUESTED" and commit == head_sha)
    if blockers:
        return False, f"blocked by org-owner CHANGES_REQUESTED review on {head_sha[:12]} by {', '.join(blockers)}"
    approvers = sorted(login for state, commit, login in latest.values()
                       if state == "APPROVED" and commit == head_sha)
    if approvers:
        return True, f"org-owner approval verified on {head_sha[:12]} by {', '.join(approvers)}"
    stale_approvers = sorted(login for state, commit, login in latest.values()
                             if state == "APPROVED" and commit != head_sha)
    if stale_approvers:
        return False, (f"no org-owner approval on {head_sha[:12]} (stale approval on older commit by "
                       f"{', '.join(stale_approvers)} — re-approve {head_sha[:12]}; "
                       "a PR label or migration note is not sufficient)")
    return False, (f"no org-owner approval on {head_sha[:12]} (an org owner from {nightly_set.COUNCIL} "
                   "must approve this exact commit; a PR label or migration note is not sufficient)")


def _resolve_head_sha(event: str, pr_head_sha: str, merge_head_sha: str | None) -> tuple[str | None, str]:
    if event == "pull_request":
        if not is_sha(pr_head_sha):
            return None, "missing or invalid PR head SHA"
        if merge_head_sha is not None and merge_head_sha != pr_head_sha:
            return None, "PR head SHA does not match the test merge commit's second parent"
        return pr_head_sha, ""
    if pr_head_sha and merge_head_sha is not None and pr_head_sha != merge_head_sha:
        return None, "PR head SHA does not match the test merge commit's second parent"
    head_sha = pr_head_sha or (merge_head_sha or "")
    if not is_sha(head_sha):
        return None, "missing or invalid PR head SHA"
    return head_sha, ""


def enforce_branch_mod_api_gate(*, event: str, base_ref: str, pr_number: str, pr_head_sha: str,
                                merge_head_sha: str | None, base_sha: str, repository: str, token: str,
                                diff_path: Path, git_text, api_get=None,
                                api_url: str = "https://api.github.com") -> tuple[int, str]:
    if not is_protected_mod_api_branch(base_ref):
        return 0, ""
    if not (event == "pull_request" or (event == "workflow_dispatch" and bool(pr_number))):
        return 0, ""
    verdict, breaking_ids, diff_err = read_diff_verdict(diff_path)
    if verdict is None:
        return 1, f"Branch mod-API gate ({base_ref}): REFUSED — {diff_err}.\n"
    if verdict in NON_BREAKING_VERDICTS and not breaking_ids:
        return 0, f"Branch mod-API gate ({base_ref}): passed (verdict: {verdict}).\n"

    def refuse(reason: str) -> tuple[int, str]:
        return 1, f"Branch mod-API gate ({base_ref}): REFUSED breaking mod-API change ({verdict}) — {reason}.\n"

    head_sha, head_err = _resolve_head_sha(event, pr_head_sha, merge_head_sha)
    if head_sha is None:
        return refuse(head_err)
    if not is_pr_number(pr_number):
        return refuse(f"invalid pull request number {pr_number!r}")
    if not isinstance(repository, str) or not _REPO_RE.fullmatch(repository):
        return refuse(f"invalid repository {repository!r}")
    if api_get is None:
        if not isinstance(token, str) or not token or _has_ctl(token):
            return refuse("missing or invalid GH_TOKEN for org-owner approval check")

        def fetch_api(path: str, *, paginate: bool = False) -> object:
            return github_api_get(path, token=token, api_url=api_url, paginate=paginate)
    else:
        fetch_api = api_get
    owner_ids, owner_err = owner_ids_for_base(base_sha, git_text)
    if not owner_ids:
        return refuse(owner_err)
    try:
        approved, detail = verify_owner_approval(repository, pr_number, head_sha, owner_ids, api_get=fetch_api)
    except ApiError as error:
        return refuse(f"GitHub API check failed: {error}")
    if approved:
        return 0, f"Branch mod-API gate ({base_ref}): breaking change ({verdict}) allowed — {detail}.\n"
    return refuse(detail)
