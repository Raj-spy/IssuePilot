"""Runs many agents in parallel: each one owns one issue end-to-end (clone -> fix -> push -> PR)."""
from __future__ import annotations
import asyncio, logging
from pathlib import Path
from .config import Settings
from .discovery import Candidate, discover
from .fixer import solve, analyze
from .github import GitHub
from .llm import LLM
from .reviewer import review_pass
from .store import Store
from . import repo as R

log = logging.getLogger("orchestrator")

PR_SYS = ("Write a concise GitHub pull request description in Markdown from the change summary. Sections: "
          "'What', 'Why', 'How tested'. Be honest: only claim tests that were actually run. If a PR template is given, "
          "follow its headings. No hype.")


class Orchestrator:
    def __init__(self, s: Settings):
        self.s, self.gh, self.llm, self.store = s, GitHub(s.github_token), LLM(s), Store(s.db_path)

    async def close(self):
        await self.gh.close()

    def workdir(self, repo: str, issue: int) -> Path:
        return self.s.workspace / repo.replace("/", "__") / f"issue-{issue}"

    async def agent(self, c: Candidate) -> None:
        s, repo, n = self.s, c.repo, c.number
        if not self.store.claim(repo, n, c.title):
            log.info("[%s#%d] already claimed", repo, n)
            return
        tag = f"[{repo}#{n}]"
        try:
            if not s.dry_run and self.store.prs_today() >= s.max_prs_per_day:
                self.store.update(repo, n, status="queued", note="daily PR cap reached")
                return
            info = await self.gh.get_repo(repo)
            base, root = info["default_branch"], self.workdir(repo, n)
            log.info("%s cloning", tag)
            await R.clone(f"https://github.com/{repo}.git", root)
            me = await self.gh.me()
            await R.git(root, "config", "user.name", me.get("name") or me["login"])
            await R.git(root, "config", "user.email", f'{me["id"]}+{me["login"]}@users.noreply.github.com')
            branch = f"issuepilot/issue-{n}"
            await R.git(root, "checkout", "-b", branch)

            log.info("%s analysing repo + solving", tag)
            brief = await analyze(self.llm, root)
            task = f"Issue #{n}: {c.title}\n\n{c.body}"
            res = await solve(s, self.llm, root, task, brief=brief)
            if not res.ok:
                log.info("%s gave up: %s", tag, res.reason)
                self.store.update(repo, n, status="skipped", note=res.reason)
                return

            await R.git(root, "add", "--", *res.changed)
            await R.git(root, "commit", "-m", f"{res.pr_title}\n\nFixes #{n}")
            diff = await R.git(root, "diff", "HEAD~1", "HEAD")

            if s.dry_run:
                out = s.workspace / "patches"
                out.mkdir(exist_ok=True)
                (out / f"{repo.replace('/', '__')}-{n}.diff").write_text(
                    f"# {res.pr_title}\n# {c.url}\n# {res.summary}\n\n{diff}")
                log.info("%s DRY RUN: patch saved to workspace/patches (files: %s)", tag, res.changed)
                self.store.update(repo, n, status="dry_run_done", branch=branch, note=res.summary[:300])
                return

            fork = await self.gh.ensure_fork(repo)
            push_url = f'https://x-access-token:{s.github_token}@github.com/{fork["full_name"]}.git'
            await R.run(["git", "push", push_url, f"{branch}:{branch}", "--force"], cwd=root)

            template = ""
            for p in (".github/pull_request_template.md", ".github/PULL_REQUEST_TEMPLATE.md", "pull_request_template.md"):
                template = R.read(root, p, 2000) or template
            body = await self.llm.chat(PR_SYS, f"Summary: {res.summary}\nFiles: {res.changed}\nIssue: #{n}\n"
                                                 f"Tests run: {'repo test suite' if s.run_tests else 'syntax checks only'}\n"
                                                 f"PR template:\n{template}", max_tokens=600)
            body += (f"\n\nFixes #{n}\n\n---\n_This PR was prepared with an AI-assisted agent (Groq Llama) and "
                     f"submitted by @{me['login']}, who is responsible for it. Feedback is welcome._")
            pr = await self.gh.create_pr(repo, f'{me["login"]}:{branch}', base, res.pr_title, body)
            log.info("%s PR opened: %s", tag, pr["html_url"])
            self.store.update(repo, n, status="pr_open", branch=branch, fork=fork["full_name"],
                              pr_number=pr["number"], pr_url=pr["html_url"], note=res.summary[:300])
        except Exception as e:  # noqa: BLE001
            log.exception("%s failed", tag)
            self.store.update(repo, n, status="error", note=str(e)[:300])

    async def run_candidates(self, cands: list[Candidate]) -> None:
        sem = asyncio.Semaphore(self.s.workers)

        async def guarded(c: Candidate):
            async with sem:
                await self.agent(c)

        await asyncio.gather(*(guarded(c) for c in cands))

    async def fix_one(self, repo: str, number: int) -> None:
        it = await self.gh.get_issue(repo, number)
        await self.run_candidates([Candidate(repo, number, it["title"], it.get("body") or "", it["html_url"])])

    async def cycle(self) -> None:
        await review_pass(self)
        cands = await discover(self.s, self.gh, self.llm, limit=self.s.workers * 2)
        fresh = [c for c in cands if not self.store.get(c.repo, c.number)]
        log.info("%d fresh candidates", len(fresh))
        for c in fresh:
            log.info("  %.0f/10 %s#%d %s -- %s", c.score, c.repo, c.number, c.title, c.reason)
        await self.run_candidates(fresh)

    async def forever(self, interval_min: int = 30) -> None:
        while True:
            try:
                await self.cycle()
            except Exception:  # noqa: BLE001
                log.exception("cycle failed")
            log.info("sleeping %d min (reviews are checked at the start of each cycle)", interval_min)
            await asyncio.sleep(interval_min * 60)
