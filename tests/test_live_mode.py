import asyncio

import pytest

from issuepilot import cli, orchestrator
from issuepilot.config import Settings
from issuepilot.discovery import Candidate
from issuepilot.fixer import FixResult
from issuepilot.safety import AllowlistConfig, RepositoryPolicy, SafetyPolicy
from issuepilot.store import Store, TaskStatus


class FakeGitHub:
    def __init__(self):
        self.write_calls = []

    async def get_issue(self, repo, number):
        return {
            "title": "Fix issue",
            "body": "Expected fix",
            "html_url": f"https://github.com/{repo}/issues/{number}",
        }

    async def get_repo(self, repo):
        return {"default_branch": "main"}

    async def get_ref(self, repo, branch):
        return {"object": {"sha": "base-sha"}}

    async def ensure_fork(self, repo):
        self.write_calls.append(("ensure_fork", repo))

    async def commit_files(self, *args, **kwargs):
        self.write_calls.append(("commit_files", args, kwargs))

    async def create_pr(self, *args, **kwargs):
        self.write_calls.append(("create_pr", args, kwargs))


def test_settings_default_to_dry_run_without_env_file(monkeypatch):
    monkeypatch.delenv("DRY_RUN", raising=False)
    assert Settings(_env_file=None).dry_run is True


def test_unlisted_repo_in_live_config_falls_back_to_diff_without_writes(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None,
        dry_run=False,
        workspace=tmp_path / "workspace",
        db_path=tmp_path / "tasks.db",
        allowlist_path=tmp_path / "missing-allowlist.yaml",
    )
    instance = orchestrator.Orchestrator.__new__(orchestrator.Orchestrator)
    instance.s = settings
    instance.safety = SafetyPolicy(settings, AllowlistConfig())
    instance.gh = FakeGitHub()
    instance.llm = object()
    instance.store = Store(settings.db_path)

    async def permitted_policy(*args, **kwargs):
        return RepositoryPolicy(True, "fixture policy")

    async def eligible(*args, **kwargs):
        return None

    async def brief(*args, **kwargs):
        return "fixture repo"

    async def solved(*args, **kwargs):
        return FixResult(True, ["app.py"], "fixture change", "Fix issue",
                         changes={"app.py": "fixed\n"}, diff="--- a/app.py\n+++ b/app.py\n")

    monkeypatch.setattr(orchestrator, "check_repository_policy", permitted_policy)
    monkeypatch.setattr(orchestrator, "check_issue_eligibility", eligible)
    monkeypatch.setattr(orchestrator, "analyze", brief)
    monkeypatch.setattr(orchestrator, "solve", solved)

    candidate = Candidate(
        "owner/repo", 12, "Fix issue", "Expected fix",
        "https://github.com/owner/repo/issues/12", 8, "fixture",
    )
    asyncio.run(instance.agent(candidate))

    task = instance.store.get("owner/repo", 12)
    assert task["status"] == TaskStatus.DRY_RUN_DONE
    assert "forced dry run" in task["note"]
    assert instance.gh.write_calls == []
    assert (settings.workspace / "patches" / "owner__repo-12.diff").exists()


def test_live_cycle_requires_yes_live_before_starting(monkeypatch):
    settings = Settings(_env_file=None, dry_run=False, github_token="test", groq_api_key="test")
    monkeypatch.setattr(cli.Settings, "load", lambda: settings)
    monkeypatch.setattr("sys.argv", ["issuepilot", "cycle"])

    with pytest.raises(SystemExit, match="requires explicit confirmation"):
        cli.main()
