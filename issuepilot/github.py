from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
from collections.abc import Callable
from urllib.parse import quote

import httpx

log = logging.getLogger("gh")


class GitHubError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class GitHub:
    def __init__(self, token: str):
        self.http = httpx.AsyncClient(
            base_url="https://api.github.com", timeout=30,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "issuepilot"})
        self._me: dict | None = None
        self._search_lock = asyncio.Lock()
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
        for attempt in range(5):
            r = await self.http.request(method, url, **kw)
            limited = r.status_code in (403, 429) and ("rate limit" in r.text.lower() or r.headers.get("retry-after"))
            if limited:
                reset = int(r.headers.get("x-ratelimit-reset", time.time() + 10))
                wait = int(r.headers.get("retry-after", 0)) or max(5, reset - int(time.time()))
                log.warning("GitHub rate limited, sleeping %ss", min(wait, 90))
                await asyncio.sleep(min(wait, 90))
                continue
            if r.status_code >= 500:
                await asyncio.sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                raise GitHubError(f"{method} {url} -> {r.status_code}: {r.text[:300]}", r.status_code)
            return r.json() if r.content else None
        raise GitHubError(f"{method} {url} failed after retries")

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
        except GitHubError:
            pass
        self._assert_write_allowed(full)
        await self._req("POST", f"/repos/{full}/forks")
        for _ in range(30):
            await asyncio.sleep(3)
            try:
                return await self._req("GET", f"/repos/{me}/{name}")
            except GitHubError:
                continue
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
