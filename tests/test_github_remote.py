import asyncio
from unittest.mock import AsyncMock
from issuepilot.github import GitHub


def test_remote_commit_preserves_file_mode_and_creates_branch():
    github = GitHub.__new__(GitHub)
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
    ])
    github.create_ref.assert_awaited_once_with("user/repo", "issuepilot/issue-1-test", "new-commit")
    github.update_ref.assert_not_awaited()
