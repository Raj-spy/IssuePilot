"""Runs many agents in parallel, using GitHub APIs without cloning repositories."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from pathlib import Path

from .config import Settings
from .discovery import Candidate, discover
from .fixer import analyze, solve
from .github import GitHub, GitHubRateLimitError
from .llm import LLM, LLMOutputError, LLMRateLimitError
from .pr_quality import build_pr_description, validate_pr_description
from .reviewer import review_pass
from .safety import (
    SafetyPolicy,
    SafetyViolation,
    check_issue_eligibility,
    check_repository_policy_cached,
)
from .store import Store

log = logging.getLogger("orchestrator")
RATE_LIMIT_RETRY_DELAY_SECONDS = 60

class Orchestrator:
    def __init__(self, s: Settings):
        self.s = s
        self.safety = SafetyPolicy.load(s)
        self.gh, self.llm, self.store = GitHub(s.github_token), LLM(s), Store(s.db_path)
        self.gh.set_write_guard(self.safety.assert_write_allowed)
        self._pr_publish_lock = asyncio.Lock()

    async def close(self):
        try:
            await self.gh.close()
        finally:
            await self.llm.close()

    async def agent(self, c: Candidate) -> None:
        s, repo, n = self.s, c.repo, c.number
        if not self.store.claim(repo, n, c.title):
            log.info("[%s#%d] already claimed", repo, n)
            return
        tag = f"[{repo}#{n}]"
        try:
            access = self.safety.authorize_repository(repo, live=False)
            if self.store.repo_flagged(repo) or self.store.repo_in_cooldown(repo):
                raise SafetyViolation(f"{repo} is in repository cooldown")
            policy = await check_repository_policy_cached(
                self.gh, repo, self.store, require_code_of_conduct=s.require_code_of_conduct
            )
            if not policy.allowed:
                raise SafetyViolation(policy.reason)
            issue = await self.gh.get_issue(repo, n)
            reason = await check_issue_eligibility(self.gh, s, self.safety, repo, issue)
            if reason:
                raise SafetyViolation(reason)
            c = Candidate(repo, n, issue["title"], issue.get("body") or "", issue["html_url"],
                          c.score, c.reason)
            if not s.dry_run and self.store.prs_today() >= s.max_prs_per_day:
                self.store.update(repo, n, status="queued", note="daily PR cap reached")
                return
            info = await self.gh.get_repo(repo)
            base = info["default_branch"]
            ref = (await self.gh.get_ref(repo, base))["object"]["sha"]
            branch = f"issuepilot/issue-{n}-{uuid.uuid4().hex[:8]}"

            self.store.update(repo, n, status="analyzing")
            log.info("%s analysing repository through GitHub APIs", tag)
            brief = await analyze(self.gh, self.llm, repo, ref)
            task = f"Issue #{n}: {c.title}\n\n{c.body}"
            res = await solve(s, self.gh, self.llm, repo, ref, task, brief=brief)
            if not res.ok:
                log.info("%s gave up: %s", tag, res.reason)
                self.store.update(repo, n, status="abstained", note=res.reason)
                return

            self.store.update(repo, n, status="patched")
            self.store.update(repo, n, status="validated")
            self.store.update(repo, n, status="reviewed")
            live_allowed = bool(access and access.maintainer_opt_in)
            if s.dry_run or not live_allowed:
                note = "configured dry run" if s.dry_run else "repository is not allowlisted; forced dry run"
                self._save_diff(repo, n, c.url, res.pr_title, res.summary, res.diff)
                log.info("%s %s: patch saved locally (files: %s)", tag, note, res.changed)
                self.store.update(repo, n, status="dry_run_done", branch=branch,
                                  note=f"{note}; {res.summary[:200]}")
                return

            autonomous = self.safety.autonomous_allowed(repo)
            body = build_pr_description(
                repo=repo, issue=n, issue_url=c.url, issue_title=c.title, issue_body=c.body,
                title=res.pr_title, summary=res.summary, paths=res.changed, model=s.model,
                human_approved=False, autonomous=autonomous and not s.approval_required,
            )
            if not (autonomous and not s.approval_required):
                self._save_diff(repo, n, c.url, res.pr_title, res.summary, res.diff)
                self._save_pr_preview(repo, n, body)
                self.store.save_approval_payload(repo, n, {
                    "action": "create_pr", "base_repo": repo, "base_branch": base, "base_sha": ref,
                    "branch": branch, "title": res.pr_title, "changes": res.changes,
                    "summary": res.summary, "issue_url": c.url, "issue_title": c.title,
                    "issue_body": c.body, "paths": res.changed,
                })
                if s.auto_approve:
                    task_id = f"{repo}#{n}"
                    if self.store.prs_today() >= s.max_prs_per_day:
                        log.info(
                            "auto-approval skipped for %s: daily PR cap reached; task remains awaiting approval",
                            task_id,
                        )
                    else:
                        log.info("auto-approving %s", task_id)
                        try:
                            await self.approve(task_id, auto_approved=True)
                        except SafetyViolation as e:
                            log.info("auto-approval skipped for %s: %s", task_id, e)
                        else:
                            return
                log.info("%s awaiting human approval; inspect workspace/patches and run issuepilot approve %s#%d",
                         tag, repo, n)
                return
            await self._publish_new_pr(repo, n, base, ref, branch, res.pr_title, body, res.changes, res.summary)
        except asyncio.CancelledError:
            log.info("%s interrupted; task is available for retry", tag)
            self.store.update(repo, n, status="failed", note="cancelled before completion; eligible for retry")
            raise
        except LLMRateLimitError as e:
            retry_at = time.time() + RATE_LIMIT_RETRY_DELAY_SECONDS
            log.warning("%s rate limited; retry available after %.0f", tag, retry_at)
            self.store.update(repo, n, status="rate_limited", next_retry_at=retry_at, note=str(e)[:300])
        except GitHubRateLimitError as e:
            retry_at = time.time() + max(e.retry_after or RATE_LIMIT_RETRY_DELAY_SECONDS, 30)
            log.warning("%s GitHub rate limited; retry available after %.0f", tag, retry_at)
            self.store.update(repo, n, status="rate_limited", next_retry_at=retry_at, note=str(e)[:300])
        except LLMOutputError as e:
            log.info("%s abstained because model output was invalid: %s", tag, e)
            self.store.update(repo, n, status="abstained", note=str(e)[:300])
        except SafetyViolation as e:
            log.info("%s blocked by safety policy: %s", tag, e)
            self.store.update(repo, n, status="skipped", note=str(e)[:300])
        except Exception as e:
            log.exception("%s failed", tag)
            self.store.update(repo, n, status="failed", note=str(e)[:300])

    def _save_diff(self, repo: str, issue: int, url: str, title: str, summary: str, diff: str) -> Path:
        out = self.s.workspace / "patches"
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"{repo.replace('/', '__')}-{issue}.diff"
        path.write_text(f"# {title}\n# {url}\n# {summary}\n\n{diff}", encoding="utf-8")
        return path

    def _save_pr_preview(self, repo: str, issue: int, body: str) -> Path:
        out = self.s.workspace / "patches"
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"{repo.replace('/', '__')}-{issue}.pr.md"
        path.write_text(body, encoding="utf-8")
        return path

    async def _publish_new_pr(self, repo: str, issue: int, base: str, base_sha: str, branch: str,
                              title: str, body: str, changes: dict[str, str], summary: str) -> None:
        async with self._pr_publish_lock:
            self.safety.assert_write_allowed(repo)
            policy = await check_repository_policy_cached(
                self.gh, repo, self.store, require_code_of_conduct=self.s.require_code_of_conduct
            )
            if not policy.allowed:
                raise SafetyViolation(policy.reason)
            validate_pr_description(title, body, list(changes), issue)
            if self.store.prs_today() >= self.s.max_prs_per_day:
                raise SafetyViolation("daily PR cap reached")
            fork = await self.gh.ensure_fork(repo)
            await self.gh.commit_files(fork["full_name"], base_sha, branch,
                                       f"{title}\n\nFixes #{issue}", changes, create_branch=True,
                                       policy_repo=repo)
            me = await self.gh.me()
            pr = await self.gh.create_pr(repo, f'{me["login"]}:{branch}', base, title, body)
            log.info("[%s#%d] PR opened: %s", repo, issue, pr["html_url"])
            self.store.update(repo, issue, status="pr_open", branch=branch, fork=fork["full_name"],
                              pr_number=pr["number"], pr_url=pr["html_url"], approval_payload=None,
                              note=summary[:300])

    async def approve(self, task_id: str, *, auto_approved: bool = False) -> None:
        try:
            repo, issue_text = task_id.rsplit("#", 1)
            issue = int(issue_text)
        except (ValueError, AttributeError) as exc:
            raise ValueError("task ID must be OWNER/REPO#ISSUE") from exc
        payload = self.store.pending_approval(repo, issue)
        if payload is None:
            raise ValueError(f"no pending approval for {repo}#{issue}")
        if self.s.dry_run:
            raise SafetyViolation("set DRY_RUN=false before approving a live GitHub write")
        self.safety.assert_write_allowed(repo)
        policy = await check_repository_policy_cached(
            self.gh, repo, self.store, require_code_of_conduct=self.s.require_code_of_conduct
        )
        if not policy.allowed:
            raise SafetyViolation(policy.reason)
        if payload["action"] == "create_pr":
            body = build_pr_description(
                repo=repo, issue=issue, issue_url=payload["issue_url"], issue_title=payload["issue_title"],
                issue_body=payload["issue_body"], title=payload["title"], summary=payload["summary"],
                paths=payload["paths"], model=self.s.model,
                human_approved=not auto_approved, autonomous=auto_approved,
            )
            await self._publish_new_pr(repo, issue, payload["base_branch"], payload["base_sha"],
                                       payload["branch"], payload["title"], body,
                                       payload["changes"], payload["summary"])
        elif payload["action"] == "update_pr":
            await self.gh.commit_files(payload["head_repo"], payload["head_sha"], payload["branch"],
                                      f"Address review feedback: {payload['summary']}", payload["changes"],
                                      create_branch=False, policy_repo=repo)
            reply = payload.get("reply", "")
            body = f"{reply}\n\nI pushed an update: {payload['summary']}" if reply else (
                f"Thanks for the review. I pushed an update: {payload['summary']}")
            await self.gh.comment(repo, payload["pr_number"], body)
            current = self.store.get(repo, issue)
            self.store.update(repo, issue, status="pr_open", approval_payload=None,
                              rounds=(current["rounds"] or 0) + 1)
        elif payload["action"] == "comment":
            await self.gh.comment(repo, payload["pr_number"], payload["reply"])
            self.store.update(repo, issue, status="pr_open", approval_payload=None)
        else:
            raise SafetyViolation(f"unsupported approval action: {payload['action']}")

    async def run_candidates(self, cands: list[Candidate]) -> None:
        sem = asyncio.Semaphore(self.s.workers)

        async def guarded(c: Candidate):
            async with sem:
                await self.agent(c)

        await asyncio.gather(*(guarded(c) for c in cands))

    async def fix_one(self, repo: str, number: int) -> None:
        self.safety.authorize_repository(repo, live=False)
        policy = await check_repository_policy_cached(
            self.gh, repo, self.store, require_code_of_conduct=self.s.require_code_of_conduct
        )
        if not policy.allowed:
            raise SafetyViolation(policy.reason)
        it = await self.gh.get_issue(repo, number)
        await self.run_candidates([Candidate(repo, number, it["title"], it.get("body") or "", it["html_url"])])

    async def retry_one(self, repo: str, number: int) -> None:
        if not self.store.reset_for_retry(repo, number):
            raise ValueError(f"{repo}#{number} is not due and retryable")
        await self.fix_one(repo, number)

    async def retry_all(self) -> None:
        for task in self.store.retryable_tasks():
            repo, issue = task["repo"], task["issue"]
            if self.store.reset_for_retry(repo, issue):
                await self.fix_one(repo, issue)

    async def cycle(self) -> None:
        await review_pass(self)
        cands = await discover(
            self.s, self.gh, self.llm, limit=self.s.workers * 2, store=self.store
        )
        fresh = [c for c in cands if not self.store.get(c.repo, c.number)]
        log.info("%d fresh candidates", len(fresh))
        for c in fresh:
            log.info("  %.0f/10 %s#%d %s -- %s", c.score, c.repo, c.number, c.title, c.reason)
        await self.run_candidates(fresh)

    async def forever(self, interval_min: int = 30) -> None:
        while True:
            try:
                await self.cycle()
            except Exception:
                log.exception("cycle failed")
            log.info("sleeping %d min (reviews are checked at the start of each cycle)", interval_min)
            await asyncio.sleep(interval_min * 60)
