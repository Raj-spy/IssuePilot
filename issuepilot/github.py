from __future__ import annotations
import asyncio, base64, logging, time
import httpx

log = logging.getLogger("gh")


class GitHubError(Exception):
    pass


class GitHub:
    def __init__(self, token: str):
        self.http = httpx.AsyncClient(
            base_url="https://api.github.com", timeout=30,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "issuepilot"})
        self._me: dict | None = None
        self._search_lock = asyncio.Lock()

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
                raise GitHubError(f"{method} {url} -> {r.status_code}: {r.text[:300]}")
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

    async def get_repo(self, full: str) -> dict:
        return await self._req("GET", f"/repos/{full}")

    async def get_issue(self, full: str, n: int) -> dict:
        return await self._req("GET", f"/repos/{full}/issues/{n}")

    async def file_text(self, full: str, path: str) -> str | None:
        try:
            d = await self._req("GET", f"/repos/{full}/contents/{path}")
        except GitHubError:
            return None
        if isinstance(d, dict) and d.get("content"):
            return base64.b64decode(d["content"]).decode("utf-8", "replace")
        return None

    async def ensure_fork(self, full: str) -> dict:
        me = (await self.me())["login"]
        name = full.split("/")[1]
        try:
            fork = await self._req("GET", f"/repos/{me}/{name}")
            if fork.get("fork"):
                return fork
        except GitHubError:
            pass
        await self._req("POST", f"/repos/{full}/forks")
        for _ in range(30):
            await asyncio.sleep(3)
            try:
                return await self._req("GET", f"/repos/{me}/{name}")
            except GitHubError:
                continue
        raise GitHubError("fork did not become ready")

    async def create_pr(self, base_repo: str, head: str, base: str, title: str, body: str) -> dict:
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

    async def comment(self, full: str, n: int, body: str) -> dict:
        return await self._req("POST", f"/repos/{full}/issues/{n}/comments", json={"body": body})
