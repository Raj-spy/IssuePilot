from __future__ import annotations

import asyncio
import base64
import logging
import random
import re
import time
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx

log = logging.getLogger("gh")
MAX_GITHUB_ATTEMPTS = 2
MAX_AUTOMATIC_RATE_LIMIT_WAIT = 120.0


class GitHubError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class GitHubRateLimitError(GitHubError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message, 429)
        self.retry_after = retry_after


def _github_retry_after(headers: httpx.Headers) -> float:
    retry_after = headers.get("retry-after")
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            try:
                return max(0.0, parsedate_to_datetime(retry_after).timestamp() - time.time())
            except (TypeError, ValueError, OverflowError):
                log.warning("Ignoring malformed GitHub Retry-After header")
    reset = headers.get("x-ratelimit-reset")
    if reset and headers.get("x-ratelimit-remaining") == "0":
        try:
            return max(0.0, float(reset) - time.time())
        except ValueError:
            log.warning("Ignoring malformed GitHub rate-limit reset header")
    return 60.0


class GitHub:
    def __init__(self, token: str):
        self.http = httpx.AsyncClient(
            base_url="https://api.github.com", timeout=httpx.Timeout(30.0, connect=10.0),
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "issuepilot"})
        self._me: dict | None = None
        self._search_lock = asyncio.Lock()
        self._rate_limit_until = 0.0
        self._rate_limit_lock = asyncio.Lock()
        self._write_guard: Callable[[str], None] | None = None

    def set_write_guard(self, guard: Callable[[str], None]) -> None:
        self._write_guard = guard

    def _assert_write_allowed(self, repo: str) -> None:
        if self._write_guard is None:
            raise GitHubError("GitHub write blocked because no safety guard is configured")
        self._write_guard(repo)

    async def close(self):
        await self.http.aclose()

    async def _req(self, method: str, url: str, **kw):
        last_retry_after: float | None = None
        for attempt in range(MAX_GITHUB_ATTEMPTS):
            await self._wait_for_rate_limit()
            for network_attempt in range(3):
                try:
                    r = await self.http.request(method, url, **kw)
                    break
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    path = url.split("?", 1)[0]
                    log.warning(
                        "GitHub network error on %s %s (%s), attempt %d/3",
                        method, path, type(exc).__name__, network_attempt + 1,
                    )
                    if network_attempt == 2:
                        raise GitHubError(
                            f"network error on {method} {path}: {type(exc).__name__}"
                        ) from exc
                    await asyncio.sleep(2 ** (network_attempt + 1))
            error_text = r.text.casefold()
            limited = r.status_code == 429 or (
                r.status_code == 403
                and (
                    "rate limit" in error_text
                    or "secondary rate" in error_text
                    or "abuse detection" in error_text
                    or bool(r.headers.get("retry-after"))
                    or r.headers.get("x-ratelimit-remaining") == "0"
                )
            )
            if limited:
                last_retry_after = _github_retry_after(r.headers)
                delay = last_retry_after + random.uniform(0.1, 0.8)
                await self._set_rate_limit(delay)
                if attempt + 1 >= MAX_GITHUB_ATTEMPTS or delay > MAX_AUTOMATIC_RATE_LIMIT_WAIT:
                    break
                log.warning(
                    "GitHub API rate limited on %s %s; pausing requests for %.0fs",
                    method, url.split("?", 1)[0], delay,
                )
                await self._wait_for_rate_limit()
                continue
            if r.status_code >= 500:
                if attempt + 1 >= MAX_GITHUB_ATTEMPTS:
                    raise GitHubError(
                        f"{method} {url} -> {r.status_code}: {r.text[:300]}",
                        r.status_code,
                    )
                await asyncio.sleep(2**attempt + random.uniform(0.1, 0.8))
                continue
            if r.status_code >= 400:
                raise GitHubError(f"{method} {url} -> {r.status_code}: {r.text[:300]}", r.status_code)
            return r.json() if r.content else None
        if last_retry_after is not None:
            raise GitHubRateLimitError(
                f"{method} {url} remained rate limited after {MAX_GITHUB_ATTEMPTS} attempts",
                retry_after=last_retry_after,
            )
        raise GitHubError(f"{method} {url} failed after retries")

    async def _set_rate_limit(self, delay: float) -> None:
        async with self._rate_limit_lock:
            self._rate_limit_until = max(self._rate_limit_until, time.monotonic() + delay)

    async def _wait_for_rate_limit(self) -> None:
        while True:
            async with self._rate_limit_lock:
                delay = self._rate_limit_until - time.monotonic()
            if delay <= 0:
                return
            await asyncio.sleep(delay + random.uniform(0.05, 0.5))

    async def _search(self, kind: str, q: str, per_page: int = 20) -> list[dict]:
        async with self._search_lock:  # search API: 30 req/min
            data = await self._req("GET", f"/search/{kind}", params={"q": q, "per_page": per_page})
            await asyncio.sleep(2.1)
        return data.get("items", [])

    async def me(self) -> dict:
        if not self._me:
            self._me = await self._req("GET", "/user")
        return self._me

    async def search_repos(self, q: str, per_page: int = 10):
        return await self._search("repositories", q + " sort:updated", per_page)

    async def search_issues(self, q: str, per_page: int = 15):
        return await self._search("issues", q, per_page)

    async def search_code(self, full: str, keywords: list[str], per_page: int = 10) -> list[dict]:
        found: dict[str, dict] = {}
        terms = []
        for keyword in keywords:
            terms.extend(re.findall(r"[\w.-]+", str(keyword)))
        for term in list(dict.fromkeys(terms))[:5]:
            if len(term) < 3:
                continue
            for item in await self._search("code", f"{term} repo:{full}", per_page):
                found[item["path"]] = item
            if len(found) >= per_page:
                break
        return list(found.values())

    async def get_repo(self, full: str) -> dict:
        return await self._req("GET", f"/repos/{full}")

    async def get_issue(self, full: str, n: int) -> dict:
        return await self._req("GET", f"/repos/{full}/issues/{n}")

    async def file_text(self, full: str, path: str, ref: str | None = None) -> str | None:
        params = {"ref": ref} if ref else None
        try:
            d = await self._req("GET", f"/repos/{full}/contents/{quote(path, safe='/')}", params=params)
        except GitHubError as e:
            if e.status_code == 404:
                return None
            raise
        if isinstance(d, dict) and d.get("content") is not None:
            if d.get("encoding") != "base64":
                raise GitHubError(f"GitHub did not return base64 content for {full}/{path}")
            return base64.b64decode(d["content"]).decode("utf-8", "replace")
        raise GitHubError(f"GitHub returned no file content for {full}/{path}")

    async def get_ref(self, full: str, branch: str) -> dict:
        return await self._req("GET", f"/repos/{full}/git/ref/heads/{quote(branch, safe='')}")

    async def get_commit(self, full: str, sha: str) -> dict:
        return await self._req("GET", f"/repos/{full}/git/commits/{sha}")

    async def get_tree(self, full: str, sha: str, *, recursive: bool = False) -> dict:
        params = {"recursive": "1"} if recursive else None
        return await self._req("GET", f"/repos/{full}/git/trees/{sha}", params=params)

    async def get_tree_entry(self, full: str, tree_sha: str, path: str) -> dict | None:
        parts = path.split("/")
        for index, part in enumerate(parts):
            tree = await self.get_tree(full, tree_sha)
            entry = next((item for item in tree.get("tree", []) if item["path"] == part), None)
            if entry is None:
                return None
            if index == len(parts) - 1:
                return entry
            if entry["type"] != "tree":
                return None
            tree_sha = entry["sha"]
        return None

    async def create_blob(self, full: str, content: str, *, policy_repo: str | None = None) -> dict:
        self._assert_write_allowed(policy_repo or full)
        return await self._req("POST", f"/repos/{full}/git/blobs",
                               json={"content": content, "encoding": "utf-8"})

    async def create_tree(self, full: str, base_tree: str, entries: list[dict], *,
                          policy_repo: str | None = None) -> dict:
        self._assert_write_allowed(policy_repo or full)
        return await self._req("POST", f"/repos/{full}/git/trees",
                               json={"base_tree": base_tree, "tree": entries})

    async def create_commit(self, full: str, message: str, tree: str, parent: str, *,
                            policy_repo: str | None = None) -> dict:
        self._assert_write_allowed(policy_repo or full)
        return await self._req("POST", f"/repos/{full}/git/commits",
                               json={"message": message, "tree": tree, "parents": [parent]})

    async def create_ref(self, full: str, branch: str, sha: str, *,
                         policy_repo: str | None = None) -> dict:
        self._assert_write_allowed(policy_repo or full)
        return await self._req("POST", f"/repos/{full}/git/refs",
                               json={"ref": f"refs/heads/{branch}", "sha": sha})

    async def update_ref(self, full: str, branch: str, sha: str, *,
                         policy_repo: str | None = None) -> dict:
        self._assert_write_allowed(policy_repo or full)
        return await self._req("PATCH", f"/repos/{full}/git/refs/heads/{quote(branch, safe='')}",
                               json={"sha": sha, "force": False})

    async def commit_files(self, full: str, base_sha: str, branch: str, message: str,
                           changes: dict[str, str], *, create_branch: bool,
                           policy_repo: str | None = None) -> dict:
        self._assert_write_allowed(policy_repo or full)
        base_commit = await self.get_commit(full, base_sha)
        base_tree = base_commit["tree"]["sha"]
        entries = []
        for path, content in changes.items():
            old = await self.get_tree_entry(full, base_tree, path)
            blob = await self.create_blob(full, content, policy_repo=policy_repo)
            entries.append({"path": path, "mode": old["mode"] if old else "100644",
                            "type": "blob", "sha": blob["sha"]})
        tree = await self.create_tree(full, base_tree, entries, policy_repo=policy_repo)
        commit = await self.create_commit(full, message, tree["sha"], base_sha, policy_repo=policy_repo)
        if create_branch:
            await self.create_ref(full, branch, commit["sha"], policy_repo=policy_repo)
        else:
            await self.update_ref(full, branch, commit["sha"], policy_repo=policy_repo)
        return commit

    async def ensure_fork(self, full: str) -> dict:
        me = (await self.me())["login"]
        name = full.split("/")[1]
        try:
            fork = await self._req("GET", f"/repos/{me}/{name}")
            if fork.get("fork"):
                return fork
        except GitHubError as exc:
            if exc.status_code != 404:
                raise
        self._assert_write_allowed(full)
        await self._req("POST", f"/repos/{full}/forks")
        for _ in range(30):
            await asyncio.sleep(3)
            try:
                return await self._req("GET", f"/repos/{me}/{name}")
            except GitHubError as exc:
                if exc.status_code != 404:
                    raise
        raise GitHubError("fork did not become ready")

    async def create_pr(self, base_repo: str, head: str, base: str, title: str, body: str) -> dict:
        self._assert_write_allowed(base_repo)
        return await self._req("POST", f"/repos/{base_repo}/pulls", json={
            "title": title, "head": head, "base": base, "body": body, "maintainer_can_modify": True})

    async def get_pr(self, full: str, n: int) -> dict:
        return await self._req("GET", f"/repos/{full}/pulls/{n}")

    async def pr_files(self, full: str, n: int) -> list[dict]:
        return await self._req("GET", f"/repos/{full}/pulls/{n}/files", params={"per_page": 100})

    async def pr_reviews(self, full: str, n: int) -> list[dict]:
        return await self._req("GET", f"/repos/{full}/pulls/{n}/reviews", params={"per_page": 100})

    async def pr_review_comments(self, full: str, n: int) -> list[dict]:
        return await self._req("GET", f"/repos/{full}/pulls/{n}/comments", params={"per_page": 100})

    async def issue_comments(self, full: str, n: int) -> list[dict]:
        return await self._req("GET", f"/repos/{full}/issues/{n}/comments", params={"per_page": 100})

    async def issue_timeline(self, full: str, n: int) -> list[dict]:
        return await self._req("GET", f"/repos/{full}/issues/{n}/timeline",
                               headers={"Accept": "application/vnd.github+json"})

    async def comment(self, full: str, n: int, body: str) -> dict:
        self._assert_write_allowed(full)
        return await self._req("POST", f"/repos/{full}/issues/{n}/comments", json={"body": body})
