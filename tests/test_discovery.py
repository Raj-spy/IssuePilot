import asyncio
from datetime import UTC, datetime, timedelta

from issuepilot.config import Settings
from issuepilot.discovery import discover
from issuepilot.schemas import IssueRelevance
from issuepilot.store import Store


class FixtureGitHub:
    def __init__(self, repos, issues_per_repo):
        self.repos = repos
        self.issues_per_repo = issues_per_repo
        self.repo_search_calls = 0
        self.repo_search_queries = []
        self.issue_search_calls = []
        self.issue_search_queries = []
        self.eligibility_calls = []

    async def file_text(self, repo, path, ref=None):
        if path == "CONTRIBUTING.md":
            return "Contributions must include tests."
        return None

    async def search_repos(self, query, per_page):
        self.repo_search_calls += 1
        self.repo_search_queries.append(query)
        return [{"full_name": repo} for repo in self.repos]

    async def search_issues(self, query, per_page):
        repo = query.split("repo:", 1)[1].split()[0]
        self.issue_search_calls.append(repo)
        self.issue_search_queries.append(query)
        created_at = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        return [
            {
                "number": issue_number,
                "title": f"Fix {issue_number}",
                "body": "A specific bug.",
                "html_url": f"https://github.com/{repo}/issues/{issue_number}",
                "created_at": created_at,
                "assignees": [],
                "labels": [],
                "user": {"login": "contributor"},
            }
            for issue_number in self.issues_per_repo
        ]

    async def issue_timeline(self, repo, number):
        self.eligibility_calls.append((repo, number, "timeline"))
        return []

    async def issue_comments(self, repo, number):
        self.eligibility_calls.append((repo, number, "comments"))
        return []


class FixtureLLM:
    def __init__(self):
        self.calls = 0

    async def json(self, system, user, *, schema, **kwargs):
        assert schema is IssueRelevance
        self.calls += 1
        return {"fit": 8, "feasible": True, "reason": "Small, relevant fix."}


def test_discovery_bounds_scored_candidates_and_filters_assigned_tasks(tmp_path):
    repos = [f"owner/repo-{index}" for index in range(8)]
    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "tasks.db",
        allowlist_path=tmp_path / "allowlist.yaml",
        profile={
            "languages": ["Python"],
            "topics": [],
            "seed_repos": repos,
            "blocklist": [],
            "labels": ["help wanted"],
            "max_issue_comments": 8,
        },
        max_repos_per_cycle=8,
        max_scored_per_cycle=5,
    )
    store = Store(settings.db_path)
    for repo in repos:
        store.cache_repository_policy(
            f"{repo}|require-code-of-conduct=0", True, "fixture policy"
        )
    store.claim(repos[0], 1, "already claimed")
    github = FixtureGitHub(repos, [1, 2, 3])
    llm = FixtureLLM()

    candidates = asyncio.run(discover(settings, github, llm, store=store))

    assert len(candidates) == 5
    assert llm.calls == 5
    assert github.repo_search_calls == 0
    assert len(github.issue_search_calls) <= 8
    assert not any(candidate.repo == "owner/repo-0" and candidate.number == 1 for candidate in candidates)
    assert ("owner/repo-0", 1, "timeline") not in github.eligibility_calls


def test_discovery_uses_the_configured_repository_cap(tmp_path):
    repos = [f"owner/repo-{index}" for index in range(10)]
    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "tasks.db",
        allowlist_path=tmp_path / "allowlist.yaml",
        profile={
            "languages": ["Python"],
            "topics": [],
            "seed_repos": repos,
            "blocklist": [],
            "labels": ["help wanted"],
        },
        max_repos_per_cycle=3,
        max_scored_per_cycle=1,
    )
    store = Store(settings.db_path)
    for repo in repos:
        store.cache_repository_policy(
            f"{repo}|require-code-of-conduct=0", True, "fixture policy"
        )
    github = FixtureGitHub(repos, [])

    asyncio.run(discover(settings, github, FixtureLLM(), store=store))

    assert len(github.issue_search_calls) == 3


def test_discovery_includes_unlabeled_issues_without_first_issue_filters(tmp_path):
    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "tasks.db",
        allowlist_path=tmp_path / "allowlist.yaml",
        profile={
            "languages": ["Python"],
            "topics": [],
            "seed_repos": [],
            "blocklist": [],
        },
        max_repos_per_cycle=1,
        max_scored_per_cycle=1,
    )
    store = Store(settings.db_path)
    store.cache_repository_policy(
        "owner/repo|require-code-of-conduct=0", True, "fixture policy"
    )
    github = FixtureGitHub(["owner/repo"], [1])

    candidates = asyncio.run(discover(settings, github, FixtureLLM(), store=store))

    assert len(candidates) == 1
    assert github.repo_search_calls == 1
    assert "good-first-issues:" not in github.repo_search_queries[0]
    assert "label:" not in github.issue_search_queries[0]
