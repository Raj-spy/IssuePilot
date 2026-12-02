"""Find open-source issues that fit the user's background."""
from __future__ import annotations

import json
import logging
import random
from dataclasses import dataclass
from datetime import date, timedelta

from .config import Settings
from .github import GitHub, GitHubError, GitHubRateLimitError
from .llm import LLM, LLMOutputError, LLMRateLimitError
from .safety import (
    SafetyPolicy,
    SafetyViolation,
    check_issue_eligibility,
    check_repository_policy,
    check_repository_policy_cached,
    untrusted_json,
)
from .schemas import IssueRelevance
from .store import Store

log = logging.getLogger("discovery")


@dataclass
class Candidate:
    repo: str
    number: int
    title: str
    body: str
    url: str
    score: float = 0.0
    reason: str = ""


REL_SYS = ("You triage open GitHub issues for a developer. Select issues that are worth solving now: "
           "clear, actionable problems with meaningful impact on users and a small, well-supported fix.\n"
           'Return JSON: {"fit": 0-10, "feasible": true|false, "reason": "<one sentence>"}. '
           "Prioritize reproducible correctness, reliability, or security defects that block or materially "
           "degrade real use. feasible=false for design discussions, questions, speculative reports, feature "
           "requests needing maintainer decisions, cosmetic or documentation-only changes, issues without clear "
           "user impact, needs for hardware or credentials, broad refactors, unclear reproduction, crashes or "
           "segfaults, OS- or CPU-architecture-specific bugs, kernel/driver issues, concurrency or performance "
           "problems, changes needing more than 2 files, or work requiring deep repository knowledge. "
           "Be strict: give fit>=8 only when the problem is specific, valuable, and the fix is evidently small "
           "and local; do not score highly merely because the topic matches the developer profile.")


async def discover(
    s: Settings,
    gh: GitHub,
    llm: LLM,
    limit: int = 10,
    *,
    store: Store | None = None,
) -> list[Candidate]:
    prof = s.profile
    safety = SafetyPolicy.load(s)
    langs, topics = prof.get("languages", ["Python"]), prof.get("topics", [])
    min_stars = prof.get("min_stars", 1000)
    pushed = (date.today() - timedelta(days=60)).isoformat()
    block = set(prof.get("blocklist", []))

    repos: list[str] = list(prof.get("seed_repos", []))
    pairs = [(l, t) for l in langs for t in (topics or [None])]
    random.shuffle(pairs)
    remaining_repo_slots = max(0, s.max_repos_per_cycle - len(set(repos)))
    for lang, topic in pairs[: min(4, remaining_repo_slots)]:
        q = f"language:{lang} stars:>={min_stars} archived:false pushed:>{pushed}"
        if topic:
            q += f" topic:{topic}"
        try:
            repos += [r["full_name"] for r in await gh.search_repos(q, 8)]
        except GitHubRateLimitError:
            raise
        except GitHubError as e:
            log.warning("repo search failed: %s", e)
    blocked_repos = {repo.casefold() for repo in block}
    repos = [r for r in dict.fromkeys(repos) if r.casefold() not in blocked_repos]
    log.info("discovered %d candidate repos", len(repos))

    cands: list[Candidate] = []
    for repo in repos[:s.max_repos_per_cycle]:
        try:
            safety.authorize_repository(repo, live=False)
        except SafetyViolation as e:
            log.info("skipping %s: %s", repo, e)
            continue
        try:
            if store is None:
                policy = await check_repository_policy(
                    gh, repo, require_code_of_conduct=s.require_code_of_conduct
                )
            else:
                policy = await check_repository_policy_cached(
                    gh, repo, store, require_code_of_conduct=s.require_code_of_conduct
                )
        except GitHubRateLimitError:
            raise
        except GitHubError as e:
            log.warning("policy lookup failed for %s: %s", repo, e)
            continue
        if not policy.allowed:
            log.info("skipping %s: %s", repo, policy.reason)
            continue
        q = f'repo:{repo} is:issue is:open no:assignee -linked:pr comments:<={prof.get("max_issue_comments", 8)}'
        try:
            items = await gh.search_issues(q, 5)
        except GitHubRateLimitError:
            raise
        except GitHubError as e:
            log.warning("issue search failed for %s: %s", repo, e)
            continue
        for it in items:
            number = it.get("number")
            if not isinstance(number, int) or it.get("pull_request") or it.get("assignees"):
                continue
            labels = {
                (label.get("name") or "").casefold()
                for label in it.get("labels", [])
                if isinstance(label, dict)
            }
            if labels.intersection({"no-ai", "no-bot"}):
                continue
            if store is not None and store.get(repo, number):
                continue
            try:
                reason = await check_issue_eligibility(gh, s, safety, repo, it)
            except GitHubRateLimitError:
                raise
            except GitHubError as e:
                log.warning("eligibility check failed for %s#%s: %s", repo, number, e)
                continue
            if reason:
                log.info("skipping %s#%d: %s", repo, number, reason)
                continue
            cands.append(Candidate(repo, number, it["title"], it.get("body") or "", it["html_url"]))
            if len(cands) >= s.max_scored_per_cycle:
                break
        if len(cands) >= s.max_scored_per_cycle:
            break

    me = {"profile_summary": prof.get("summary", ""), "languages": langs, "topics": topics}
    for c in cands:
        try:
            prompt = {
                "developer_profile": untrusted_json("developer profile", json.dumps(me)),
                "issue": untrusted_json("issue", f"{c.repo} #{c.number}\n{c.title}\n{c.body[:1800]}"),
            }
            r = await llm.json(REL_SYS, json.dumps(prompt), schema=IssueRelevance)
            c.score = float(r.get("fit", 0)) if r.get("feasible") else 0.0
            c.reason = str(r.get("reason", ""))
        except LLMRateLimitError:
            raise
        except LLMOutputError as e:
            log.warning("scoring failed for %s#%s: %s", c.repo, c.number, e)
    ranked = sorted([c for c in cands if c.score >= 7], key=lambda c: c.score, reverse=True)
    return ranked[:limit]
