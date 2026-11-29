import asyncio
from unittest.mock import AsyncMock

import pytest

from issuepilot.github import GitHub, GitHubError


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
