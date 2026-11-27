"""Runs many agents in parallel, using GitHub APIs without cloning repositories."""
from __future__ import annotations
import asyncio, logging
import uuid
from .config import Settings
from .discovery import Candidate, discover
from .fixer import solve, analyze
from .github import GitHub
from .llm import LLM
from .reviewer import review_pass
from .store import Store

log = logging.getLogger("orchestrator")

PR_SYS = ("Write a concise GitHub pull request description in Markdown from the change summary. Sections: "
          "'What', 'Why', 'How tested'. Be honest: tests were not run locally and repository CI should validate the "
          "change. If a PR template is given, follow its headings. No hype.")


class Orchestrator:
    def __init__(self, s: Settings):
        self.s, self.gh, self.llm, self.store = s, GitHub(s.github_token), LLM(s), Store(s.db_path)

    async def close(self):
        await self.gh.close()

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
            base = info["default_branch"]
            ref = (await self.gh.get_ref(repo, base))["object"]["sha"]
            me = await self.gh.me()
            branch = f"issuepilot/issue-{n}-{uuid.uuid4().hex[:8]}"

            log.info("%s analysing repository through GitHub APIs", tag)
            brief = await analyze(self.gh, self.llm, repo, ref)
            task = f"Issue #{n}: {c.title}\n\n{c.body}"
            res = await solve(s, self.gh, self.llm, repo, ref, task, brief=brief)
            if not res.ok:
                log.info("%s gave up: %s", tag, res.reason)
                self.store.update(repo, n, status="skipped", note=res.reason)
                return

            if s.dry_run:
                out = s.workspace / "patches"
                out.mkdir(exist_ok=True)
                (out / f"{repo.replace('/', '__')}-{n}.diff").write_text(
                    f"# {res.pr_title}\n# {c.url}\n# {res.summary}\n\n{res.diff}")
                log.info("%s DRY RUN: patch saved to workspace/patches (files: %s)", tag, res.changed)
                self.store.update(repo, n, status="dry_run_done", branch=branch, note=res.summary[:300])
                return

            fork = await self.gh.ensure_fork(repo)
            await self.gh.commit_files(fork["full_name"], ref, branch,
                                       f"{res.pr_title}\n\nFixes #{n}", res.changes, create_branch=True)

            template = ""
            for p in (".github/pull_request_template.md", ".github/PULL_REQUEST_TEMPLATE.md", "pull_request_template.md"):
                template = (await self.gh.file_text(repo, p, ref=ref) or template)[:2000]
            body = await self.llm.chat(PR_SYS, f"Summary: {res.summary}\nFiles: {res.changed}\nIssue: #{n}\n"
                                                 "Tests run locally: no (repository CI should validate this PR)\n"
                                                 f"PR template:\n{template}", max_tokens=600)
            body += (f"\n\nFixes #{n}\n\n---\n_This PR was prepared with an AI-assisted agent and "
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
