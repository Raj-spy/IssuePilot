import asyncio

import pytest

from issuepilot import cli, orchestrator
from issuepilot.config import Settings
from issuepilot.discovery import Candidate
from issuepilot.fixer import FixResult
from issuepilot.github import GitHubRateLimitError
from issuepilot.llm import LLMOutputError, LLMRateLimitError
from issuepilot.safety import (
    AllowlistConfig,
    RepositoryAccess,
    RepositoryPolicy,
    SafetyPolicy,
)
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
        return {"full_name": "agent/repo"}

    async def commit_files(self, *args, **kwargs):
        self.write_calls.append(("commit_files", args, kwargs))

    async def create_pr(self, *args, **kwargs):
        self.write_calls.append(("create_pr", args, kwargs))
        return {"number": 123, "html_url": "https://github.com/owner/repo/pull/123"}

    async def me(self):
        return {"login": "agent"}


def make_agent(tmp_path, monkeypatch, solve_fn, *, auto_approve=False, allowlisted=False, max_prs_per_day=3):
    settings = Settings(
        _env_file=None,
        dry_run=False,
        auto_approve=auto_approve,
        max_prs_per_day=max_prs_per_day,
        workspace=tmp_path / "workspace",
        db_path=tmp_path / "tasks.db",
        allowlist_path=tmp_path / "missing-allowlist.yaml",
    )
    instance = orchestrator.Orchestrator.__new__(orchestrator.Orchestrator)
    instance.s = settings
    allowlist = AllowlistConfig(
        repositories={
            "owner/repo": RepositoryAccess(maintainer_opt_in=True)
        } if allowlisted else {}
    )
    instance.safety = SafetyPolicy(settings, allowlist)
    instance.gh = FakeGitHub()
    instance.llm = object()
    instance.store = Store(settings.db_path)
    instance._pr_publish_lock = asyncio.Lock()

    async def permitted_policy(*args, **kwargs):
        return RepositoryPolicy(True, "fixture policy")

    async def eligible(*args, **kwargs):
        return None

    async def brief(*args, **kwargs):
        return "fixture repo"

    monkeypatch.setattr(orchestrator, "check_repository_policy_cached", permitted_policy)
    monkeypatch.setattr(orchestrator, "check_issue_eligibility", eligible)
    monkeypatch.setattr(orchestrator, "analyze", brief)
    monkeypatch.setattr(orchestrator, "solve", solve_fn)
    return instance


def candidate():
    return Candidate(
        "owner/repo", 12, "Fix issue", "Expected fix",
        "https://github.com/owner/repo/issues/12", 8, "fixture",
    )


def test_settings_default_to_dry_run_without_env_file(monkeypatch):
    monkeypatch.delenv("DRY_RUN", raising=False)
    settings = Settings(_env_file=None)
    assert settings.dry_run is True
    assert settings.auto_approve is False


def test_auto_approve_reads_environment_opt_in_without_loading_env_file(monkeypatch):
    monkeypatch.setenv("AUTO_APPROVE", "true")
    assert Settings(_env_file=None).auto_approve is True


def test_unlisted_repo_in_live_config_falls_back_to_diff_without_writes(tmp_path, monkeypatch):
    async def solved(*args, **kwargs):
        return FixResult(True, ["app.py"], "fixture change", "Fix issue",
                         changes={"app.py": "fixed\n"}, diff="--- a/app.py\n+++ b/app.py\n")

    instance = make_agent(tmp_path, monkeypatch, solved, auto_approve=True)
    asyncio.run(instance.agent(candidate()))

    task = instance.store.get("owner/repo", 12)
    assert task["status"] == TaskStatus.DRY_RUN_DONE
    assert "forced dry run" in task["note"]
    assert instance.gh.write_calls == []
    assert (instance.s.workspace / "patches" / "owner__repo-12.diff").exists()


def test_auto_approve_publishes_a_prepared_fix_for_allowlisted_repo(tmp_path, monkeypatch):
    async def solved(*args, **kwargs):
        return FixResult(True, ["app.py"], "fixture change", "Resolve issue behavior",
                         changes={"app.py": "fixed\n"}, diff="--- a/app.py\n+++ b/app.py\n")

    instance = make_agent(
        tmp_path, monkeypatch, solved, auto_approve=True, allowlisted=True
    )
    asyncio.run(instance.agent(candidate()))

    task = instance.store.get("owner/repo", 12)
    assert task["status"] == TaskStatus.PR_OPEN
    assert task["pr_url"] == "https://github.com/owner/repo/pull/123"
    assert [call[0] for call in instance.gh.write_calls] == [
        "ensure_fork", "commit_files", "create_pr"
    ]
    pr_body = instance.gh.write_calls[-1][1][4]
    assert "did not collect human approval" in pr_body
    assert "human operator reviewed and approved" not in pr_body


def test_auto_approve_disabled_keeps_allowlisted_fix_pending(tmp_path, monkeypatch):
    async def solved(*args, **kwargs):
        return FixResult(True, ["app.py"], "fixture change", "Resolve issue behavior",
                         changes={"app.py": "fixed\n"}, diff="--- a/app.py\n+++ b/app.py\n")

    instance = make_agent(tmp_path, monkeypatch, solved, allowlisted=True)
    asyncio.run(instance.agent(candidate()))

    task = instance.store.get("owner/repo", 12)
    assert task["status"] == TaskStatus.AWAITING_APPROVAL
    assert instance.store.pending_approval("owner/repo", 12) is not None
    assert instance.gh.write_calls == []


def test_auto_approve_stays_pending_when_daily_pr_cap_is_reached(tmp_path, monkeypatch):
    async def solved(*args, **kwargs):
        return FixResult(True, ["app.py"], "fixture change", "Resolve issue behavior",
                         changes={"app.py": "fixed\n"}, diff="--- a/app.py\n+++ b/app.py\n")

    instance = make_agent(
        tmp_path, monkeypatch, solved, auto_approve=True, allowlisted=True, max_prs_per_day=1
    )
    counts = iter([0, 0, 1])
    monkeypatch.setattr(instance.store, "prs_today", lambda: next(counts))
    asyncio.run(instance.agent(candidate()))

    task = instance.store.get("owner/repo", 12)
    assert task["status"] == TaskStatus.AWAITING_APPROVAL
    assert instance.store.pending_approval("owner/repo", 12) is not None
    assert instance.gh.write_calls == []


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (LLMRateLimitError("provider throttled"), TaskStatus.RATE_LIMITED),
        (LLMOutputError("invalid structured output"), TaskStatus.ABSTAINED),
    ],
)
def test_llm_errors_map_to_retryable_or_abstained_status(tmp_path, monkeypatch, error, expected_status):
    async def raising_solve(*args, **kwargs):
        raise error

    instance = make_agent(tmp_path, monkeypatch, raising_solve)
    asyncio.run(instance.agent(candidate()))

    task = instance.store.get("owner/repo", 12)
    assert task["status"] == expected_status
    assert task["status"] not in {"claimed", "analyzing", "working"}
    if expected_status == TaskStatus.RATE_LIMITED:
        assert task["next_retry_at"] is not None


def test_cancellation_marks_task_failed_and_retryable(tmp_path, monkeypatch):
    async def cancel_solve(*args, **kwargs):
        raise asyncio.CancelledError

    instance = make_agent(tmp_path, monkeypatch, cancel_solve)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(instance.agent(candidate()))

    task = instance.store.get("owner/repo", 12)
    assert task["status"] == TaskStatus.FAILED
    assert "eligible for retry" in task["note"]
    assert instance.store.reset_for_retry("owner/repo", 12)


def test_cli_exits_cleanly_on_keyboard_interrupt(monkeypatch):
    settings = Settings(_env_file=None)
    monkeypatch.setattr(cli.Settings, "load", lambda: settings)
    monkeypatch.setattr("sys.argv", ["issuepilot", "status"])

    def interrupt(coroutine):
        coroutine.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.asyncio, "run", interrupt)

    with pytest.raises(SystemExit) as exit_error:
        cli.main()

    assert exit_error.value.code == 130


def test_live_cycle_requires_yes_live_before_starting(monkeypatch):
    settings = Settings(_env_file=None, dry_run=False, github_token="test", gemini_api_key="test")
    monkeypatch.setattr(cli.Settings, "load", lambda: settings)
    monkeypatch.setattr("sys.argv", ["issuepilot", "cycle"])

    with pytest.raises(SystemExit, match="requires explicit confirmation"):
        cli.main()


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["issuepilot", "retry", "owner/repo", "12"], ("one", "owner/repo", 12)),
        (["issuepilot", "retry", "--all-retryable"], ("all",)),
    ],
)
def test_retry_cli_dispatches_requested_retry_mode(monkeypatch, argv, expected):
    settings = Settings(_env_file=None, github_token="test", gemini_api_key="test")
    calls = []

    class FakeOrchestrator:
        def __init__(self, _settings):
            pass

        async def retry_one(self, repo, issue):
            calls.append(("one", repo, issue))

        async def retry_all(self):
            calls.append(("all",))

        async def close(self):
            return None

    monkeypatch.setattr(cli.Settings, "load", lambda: settings)
    monkeypatch.setattr(cli, "Orchestrator", FakeOrchestrator)
    monkeypatch.setattr("sys.argv", argv)

    cli.main()

    assert calls == [expected]


def test_cli_reports_persistent_github_rate_limit_without_traceback(monkeypatch):
    settings = Settings(_env_file=None, dry_run=True, github_token="test", gemini_api_key="test")
    closed = []

    class RateLimitedOrchestrator:
        def __init__(self, _settings):
            pass

        async def cycle(self):
            raise GitHubRateLimitError("GitHub API remains limited", retry_after=45)

        async def close(self):
            closed.append(True)

    monkeypatch.setattr(cli.Settings, "load", lambda: settings)
    monkeypatch.setattr(cli, "Orchestrator", RateLimitedOrchestrator)
    monkeypatch.setattr("sys.argv", ["issuepilot", "cycle"])

    with pytest.raises(SystemExit, match="stopped discovery without further requests"):
        cli.main()

    assert closed == [True]
