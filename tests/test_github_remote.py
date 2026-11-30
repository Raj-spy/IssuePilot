import asyncio
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from issuepilot.github import (
    GitHub,
    GitHubError,
    GitHubRateLimitError,
    _github_retry_after,
)


def test_write_guard_is_required_before_any_remote_write():
    github = GitHub.__new__(GitHub)
    github._write_guard = None
    with pytest.raises(GitHubError, match="no safety guard"):
        github._assert_write_allowed("owner/repo")


def test_recursive_tree_request_sets_recursive_query_parameter():
    github = GitHub.__new__(GitHub)
    github._req = AsyncMock(return_value={"truncated": False, "tree": []})

    result = asyncio.run(github.get_tree("owner/repo", "tree-sha", recursive=True))

    assert result == {"truncated": False, "tree": []}
    github._req.assert_awaited_once_with(
        "GET", "/repos/owner/repo/git/trees/tree-sha", params={"recursive": "1"}
    )


def test_github_rate_limit_honors_retry_after_and_retries(monkeypatch):
    class ScriptedHTTP:
        def __init__(self):
            self.responses = [
                httpx.Response(
                    429, headers={"Retry-After": "3"},
                    text="rate limit", request=httpx.Request("GET", "https://api.github.com/test"),
                ),
                httpx.Response(
                    200, json={"ok": True},
                    request=httpx.Request("GET", "https://api.github.com/test"),
                ),
            ]

        async def request(self, method, url, **kwargs):
            return self.responses.pop(0)

    github = GitHub.__new__(GitHub)
    github.http = ScriptedHTTP()
    github._rate_limit_until = 0.0
    github._rate_limit_lock = asyncio.Lock()
    github._wait_for_rate_limit = AsyncMock()
    github._set_rate_limit = AsyncMock()
    monkeypatch.setattr("issuepilot.github.random.uniform", lambda _a, _b: 0.25)

    result = asyncio.run(github._req("GET", "/test"))

    assert result == {"ok": True}
    github._set_rate_limit.assert_awaited_once_with(3.25)


def test_github_rate_limit_raises_typed_error_after_bounded_attempts():
    class ScriptedHTTP:
        def __init__(self):
            self.calls = 0

        async def request(self, method, url, **kwargs):
            self.calls += 1
            return httpx.Response(
                403,
                headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1234"},
                text='{"message":"API rate limit exceeded"}',
                request=httpx.Request(method, "https://api.github.com/test"),
            )

    github = GitHub.__new__(GitHub)
    github.http = ScriptedHTTP()
    github._rate_limit_until = 0.0
    github._rate_limit_lock = asyncio.Lock()
    github._wait_for_rate_limit = AsyncMock()
    github._set_rate_limit = AsyncMock()

    with pytest.raises(GitHubRateLimitError) as error:
        asyncio.run(github._req("GET", "/test"))

    assert github.http.calls == 2
    assert error.value.retry_after == pytest.approx(0.0, abs=1.0)


def test_long_github_retry_after_opens_shared_pause_without_blocking_cycle():
    class ScriptedHTTP:
        def __init__(self):
            self.calls = 0

        async def request(self, method, url, **kwargs):
            self.calls += 1
            return httpx.Response(
                429,
                headers={"Retry-After": "900"},
                text="rate limit",
                request=httpx.Request(method, "https://api.github.com/test"),
            )

    github = GitHub.__new__(GitHub)
    github.http = ScriptedHTTP()
    github._rate_limit_until = 0.0
    github._rate_limit_lock = asyncio.Lock()
    github._wait_for_rate_limit = AsyncMock()
    github._set_rate_limit = AsyncMock()

    with pytest.raises(GitHubRateLimitError) as error:
        asyncio.run(github._req("GET", "/test"))

    assert github.http.calls == 1
    github._set_rate_limit.assert_awaited_once()
    assert error.value.retry_after == 900


def test_github_retry_after_supports_http_date_and_rate_limit_reset():
    date_response = httpx.Response(
        429,
        headers={"Retry-After": "Mon, 30 Nov 2026 12:00:00 GMT"},
        request=httpx.Request("GET", "https://api.github.com/test"),
    )
    reset_response = httpx.Response(
        403,
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1234"},
        request=httpx.Request("GET", "https://api.github.com/test"),
    )

    assert _github_retry_after(date_response.headers) >= 0
    assert _github_retry_after(reset_response.headers) == pytest.approx(0.0, abs=1.0)


def test_github_rate_limit_without_retry_headers_uses_conservative_cooldown(monkeypatch):
    class ScriptedHTTP:
        def __init__(self):
            self.responses = [
                httpx.Response(
                    403, text="You have exceeded a secondary rate limit",
                    request=httpx.Request("GET", "https://api.github.com/test"),
                ),
                httpx.Response(
                    200, json={"ok": True},
                    request=httpx.Request("GET", "https://api.github.com/test"),
                ),
            ]

        async def request(self, method, url, **kwargs):
            return self.responses.pop(0)

    github = GitHub.__new__(GitHub)
    github.http = ScriptedHTTP()
    github._rate_limit_until = 0.0
    github._rate_limit_lock = asyncio.Lock()
    github._wait_for_rate_limit = AsyncMock()
    github._set_rate_limit = AsyncMock()
    monkeypatch.setattr("issuepilot.github.random.uniform", lambda _a, _b: 0.25)

    result = asyncio.run(github._req("GET", "/test"))

    assert result == {"ok": True}
    github._set_rate_limit.assert_awaited_once_with(60.25)


def test_ensure_fork_does_not_treat_rate_limit_as_missing_fork():
    github = GitHub.__new__(GitHub)
    github.me = AsyncMock(return_value={"login": "agent"})
    github._req = AsyncMock(side_effect=GitHubRateLimitError("limited", retry_after=20))
    github._assert_write_allowed = Mock()

    with pytest.raises(GitHubRateLimitError):
        asyncio.run(github.ensure_fork("owner/repo"))

    github._req.assert_awaited_once_with("GET", "/repos/agent/repo")
    github._assert_write_allowed.assert_not_called()


def test_remote_commit_preserves_file_mode_and_creates_branch():
    github = GitHub.__new__(GitHub)
    github.set_write_guard(lambda repo: None)
    github.get_commit = AsyncMock(return_value={"tree": {"sha": "base-tree"}})
    github.get_tree_entry = AsyncMock(side_effect=[{"mode": "100755"}, None])
    github.create_blob = AsyncMock(side_effect=[{"sha": "edited-blob"}, {"sha": "new-blob"}])
    github.create_tree = AsyncMock(return_value={"sha": "new-tree"})
    github.create_commit = AsyncMock(return_value={"sha": "new-commit"})
    github.create_ref = AsyncMock()
    github.update_ref = AsyncMock()

    commit = asyncio.run(github.commit_files(
        "user/repo", "base-commit", "issuepilot/issue-1-test", "Fix issue",
        {"scripts/check.sh": "echo fixed\n", "tests/new.py": "assert True\n"},
        create_branch=True,
    ))

    assert commit == {"sha": "new-commit"}
    github.create_tree.assert_awaited_once_with("user/repo", "base-tree", [
        {"path": "scripts/check.sh", "mode": "100755", "type": "blob", "sha": "edited-blob"},
        {"path": "tests/new.py", "mode": "100644", "type": "blob", "sha": "new-blob"},
    ], policy_repo=None)
    github.create_ref.assert_awaited_once_with(
        "user/repo", "issuepilot/issue-1-test", "new-commit", policy_repo=None)
    github.update_ref.assert_not_awaited()
