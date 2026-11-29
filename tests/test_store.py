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


@pytest.mark.parametrize("status", ["rate_limited", "abstained", "failed", "queued"])
def test_retry_resets_only_allowed_task_statuses(tmp_path, status):
    store = Store(tmp_path / f"{status}.db")
    store.claim("owner/repo", 1)
    if status != "claimed":
        store.update("owner/repo", 1, status=status)

    assert store.reset_for_retry("owner/repo", 1, now=10_000)
    assert store.get("owner/repo", 1)["status"] == TaskStatus.QUEUED
    assert store.claim("owner/repo", 1)
    assert store.get("owner/repo", 1)["status"] == TaskStatus.CLAIMED


def test_rate_limited_task_waits_until_scheduled_retry_time(tmp_path):
    store = Store(tmp_path / "retry.db")
    store.claim("owner/repo", 1)
    store.update("owner/repo", 1, status=TaskStatus.RATE_LIMITED, next_retry_at=200)

    assert not store.reset_for_retry("owner/repo", 1, now=199)
    assert store.reset_for_retry("owner/repo", 1, now=200)


def test_non_retryable_task_is_not_reset(tmp_path):
    store = Store(tmp_path / "retry.db")
    store.claim("owner/repo", 1)
    store.update("owner/repo", 1, status=TaskStatus.ANALYZING)

    assert not store.reset_for_retry("owner/repo", 1, now=10_000)
    assert store.get("owner/repo", 1)["status"] == TaskStatus.ANALYZING
