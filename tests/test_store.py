import pytest

from issuepilot.store import InvalidTaskTransition, Store, TaskStatus


def test_task_state_machine_rejects_illegal_transition(tmp_path):
    store = Store(tmp_path / "tasks.db")
    assert store.claim("owner/repo", 1, "test")
    assert store.get("owner/repo", 1)["status"] == TaskStatus.CLAIMED
    store.update("owner/repo", 1, status=TaskStatus.ANALYZING)
    with pytest.raises(InvalidTaskTransition, match="analyzing -> pr_open"):
        store.update("owner/repo", 1, status=TaskStatus.PR_OPEN)


def test_approval_payload_round_trips_and_requires_pending_state(tmp_path):
    store = Store(tmp_path / "tasks.db")
    store.claim("owner/repo", 1)
    store.update("owner/repo", 1, status="analyzing")
    store.update("owner/repo", 1, status="patched")
    store.update("owner/repo", 1, status="validated")
    store.update("owner/repo", 1, status="reviewed")
    payload = {"action": "create_pr", "changes": {"file.py": "pass\n"}}
    store.save_approval_payload("owner/repo", 1, payload)

    assert store.pending_approval("owner/repo", 1) == payload
    assert store.pending_approval("owner/repo", 2) is None


def test_repo_cooldown_flag(tmp_path):
    store = Store(tmp_path / "tasks.db")
    assert not store.repo_flagged("owner/repo")
    store.set_repo_cooldown("owner/repo", "stop request", 4_000_000_000)
    assert store.repo_flagged("owner/repo")
