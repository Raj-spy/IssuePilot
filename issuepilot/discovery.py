"""Find open-source issues that fit the user's background."""
from __future__ import annotations
import logging, random
from dataclasses import dataclass
from datetime import date, timedelta
from .config import Settings
from .github import GitHub, GitHubError
from .llm import LLM
from .repo import bans_ai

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


REL_SYS = ("You triage GitHub issues for a developer. Given the developer profile and an issue, rate how well "
           "the issue fits the developer AND how likely a small, self-contained code change can fix it.\n"
           'Return JSON: {"fit": 0-10, "feasible": true|false, "reason": "<one sentence>"}. '
           "feasible=false for: design discussions, questions, feature requests needing maintainer decisions, "
           "needs hardware/credentials, large refactors, or unclear reproduction.")


async def repo_allows_ai(gh: GitHub, repo: str) -> bool:
    docs = [await gh.file_text(repo, p) for p in ("CONTRIBUTING.md", ".github/CONTRIBUTING.md", "README.md", "AI_POLICY.md")]
    return not bans_ai(*docs)


async def discover(s: Settings, gh: GitHub, llm: LLM, limit: int = 10) -> list[Candidate]:
    prof = s.profile
    langs, topics = prof.get("languages", ["Python"]), prof.get("topics", [])
    min_stars = prof.get("min_stars", 1000)
    pushed = (date.today() - timedelta(days=60)).isoformat()
    block = set(prof.get("blocklist", []))

    repos: list[str] = list(prof.get("seed_repos", []))
    pairs = [(l, t) for l in langs for t in (topics or [None])]
    random.shuffle(pairs)
    for lang, topic in pairs[:4]:
        q = f"language:{lang} stars:>={min_stars} archived:false pushed:>{pushed} good-first-issues:>2"
        if topic:
            q += f" topic:{topic}"
        try:
            repos += [r["full_name"] for r in await gh.search_repos(q, 8)]
        except GitHubError as e:
            log.warning("repo search failed: %s", e)
    repos = [r for r in dict.fromkeys(repos) if r not in block]
    log.info("discovered %d candidate repos", len(repos))

    cands: list[Candidate] = []
    for repo in repos[:12]:
        label_q = "label:" + ",".join(f'"{l}"' for l in prof.get("labels", ["good first issue"]))
        q = f'repo:{repo} is:issue is:open no:assignee -linked:pr {label_q} comments:<={prof.get("max_issue_comments", 8)}'
        try:
            items = await gh.search_issues(q, 5)
        except GitHubError as e:
            log.warning("issue search failed for %s: %s", repo, e)
            continue
        if items and not await repo_allows_ai(gh, repo):
            log.info("skipping %s: contributing docs appear to restrict AI-generated contributions", repo)
            continue
        for it in items:
            cands.append(Candidate(repo, it["number"], it["title"], it.get("body") or "", it["html_url"]))

    me = f'Profile: {prof.get("summary", "")}\nLanguages: {langs}\nTopics: {topics}'
    for c in cands:
        try:
            r = await llm.json(REL_SYS, f"{me}\n\nIssue in {c.repo} #{c.number}: {c.title}\n{c.body[:1800]}", max_tokens=200)
            c.score = float(r.get("fit", 0)) if r.get("feasible") else 0.0
            c.reason = str(r.get("reason", ""))
        except Exception as e:  # noqa: BLE001
            log.warning("scoring failed for %s#%s: %s", c.repo, c.number, e)
    ranked = sorted([c for c in cands if c.score >= 6], key=lambda c: c.score, reverse=True)
    return ranked[:limit]
