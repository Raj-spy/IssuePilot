from __future__ import annotations

import json
import sqlite3
import threading
import time
from enum import StrEnum
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
  repo TEXT, issue INTEGER, title TEXT, status TEXT, branch TEXT, fork TEXT,
  pr_number INTEGER, pr_url TEXT, rounds INTEGER DEFAULT 0, note TEXT,
  created REAL, updated REAL, PRIMARY KEY(repo, issue));
CREATE TABLE IF NOT EXISTS seen(key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS repo_flags(
  repo TEXT PRIMARY KEY, reason TEXT NOT NULL, until REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS repo_policy_cache(
  repo TEXT PRIMARY KEY, allowed INTEGER NOT NULL, reason TEXT NOT NULL, checked_at REAL NOT NULL
);
"""
MIGRATION_COLUMNS = {
    "approval_payload": "TEXT",
    "next_retry_at": "REAL",
}


class TaskStatus(StrEnum):
    CLAIMED = "claimed"
    ANALYZING = "analyzing"
    PATCHED = "patched"
    VALIDATED = "validated"
    REVIEWED = "reviewed"
    AWAITING_APPROVAL = "awaiting_approval"
    PR_OPEN = "pr_open"
    MERGED = "merged"
    CLOSED = "closed"
    ABANDONED = "abandoned"
    FAILED = "failed"
    RATE_LIMITED = "rate_limited"
    ABSTAINED = "abstained"
    QUEUED = "queued"
    SKIPPED = "skipped"
    DRY_RUN_DONE = "dry_run_done"


class InvalidTaskTransition(Exception):
    pass


TRANSITIONS = {
    "claimed": {"analyzing", "queued", "skipped", "failed", "rate_limited", "abstained"},
    "analyzing": {"patched", "skipped", "failed", "rate_limited", "abstained"},
    "patched": {"validated", "failed", "rate_limited", "abstained"},
    "validated": {"reviewed", "dry_run_done", "failed", "rate_limited", "abstained"},
    "reviewed": {
        "awaiting_approval", "pr_open", "dry_run_done", "failed", "rate_limited", "abstained"
    },
    "awaiting_approval": {"pr_open", "abandoned", "failed"},
    "pr_open": {"awaiting_approval", "merged", "closed", "abandoned"},
    "queued": {"claimed", "abandoned", "failed", "rate_limited", "abstained"},
    "working": {"analyzing", "queued", "skipped", "failed", "rate_limited", "abstained"},
    "error": {"claimed", "abandoned"},
    "skipped": {"claimed", "abandoned"},
    "dry_run_done": {"claimed", "abandoned"},
    "failed": {"claimed", "abandoned", "queued"},
    "rate_limited": {"claimed", "abandoned", "queued"},
    "abstained": {"claimed", "abandoned", "queued"},
    "closed": {"claimed", "abandoned"},
    "merged": set(),
    "abandoned": set(),
}


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)
            existing = {row["name"] for row in self.db.execute("PRAGMA table_info(tasks)")}
            for name, kind in MIGRATION_COLUMNS.items():
                if name not in existing:
                    self.db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {kind}")
            self.db.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied REAL)")
            self.db.execute("INSERT OR IGNORE INTO schema_migrations(version, applied) VALUES(1, ?)", (time.time(),))
            self.db.execute("UPDATE tasks SET status='claimed' WHERE status='working'")
            self.db.execute("UPDATE tasks SET status='failed' WHERE status='error'")
            self.db.commit()

    def claim(self, repo: str, issue: int, title: str = "") -> bool:
        """Atomically reserve an issue so parallel agents never collide."""
        with self.lock:
            try:
                self.db.execute("INSERT INTO tasks(repo,issue,title,status,created,updated) VALUES(?,?,?,?,?,?)",
                                (repo, issue, title, TaskStatus.CLAIMED, time.time(), time.time()))
                self.db.commit()
                return True
            except sqlite3.IntegrityError:
                now = time.time()
                cursor = self.db.execute(
                    "UPDATE tasks SET status=?,title=?,note=NULL,next_retry_at=NULL,updated=? "
                    "WHERE repo=? AND issue=? AND status IN ('queued','rate_limited','abstained','failed') "
                    "AND (next_retry_at IS NULL OR next_retry_at<=?)",
                    (TaskStatus.CLAIMED, title, now, repo, issue, now),
                )
                self.db.commit()
                return cursor.rowcount == 1

    def update(self, repo: str, issue: int, **fields):
        fields["updated"] = time.time()
        allowed = {"title", "status", "branch", "fork", "pr_number", "pr_url", "rounds", "note",
                   "approval_payload", "next_retry_at"}
        invalid = set(fields) - allowed - {"updated"}
        if invalid:
            raise ValueError(f"unsupported task fields: {', '.join(sorted(invalid))}")
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.lock:
            if "status" in fields:
                row = self.db.execute("SELECT status FROM tasks WHERE repo=? AND issue=?",
                                      (repo, issue)).fetchone()
                if row is None:
                    raise KeyError(f"task not found: {repo}#{issue}")
                current, target = row["status"], str(fields["status"])
                if target != current and target not in TRANSITIONS.get(current, set()):
                    raise InvalidTaskTransition(f"illegal task transition {current} -> {target} for {repo}#{issue}")
            self.db.execute(f"UPDATE tasks SET {cols} WHERE repo=? AND issue=?", (*fields.values(), repo, issue))
            self.db.commit()

    def get(self, repo: str, issue: int):
        with self.lock:
            return self.db.execute("SELECT * FROM tasks WHERE repo=? AND issue=?", (repo, issue)).fetchone()

    def open_prs(self):
        with self.lock:
            return self.db.execute("SELECT * FROM tasks WHERE status='pr_open'").fetchall()

    def all(self):
        with self.lock:
            return self.db.execute("SELECT * FROM tasks ORDER BY updated DESC").fetchall()

    def cached_repository_policy(
        self,
        repo: str,
        *,
        ttl_seconds: float = 86400,
        now: float | None = None,
    ) -> tuple[bool, str] | None:
        current_time = time.time() if now is None else now
        with self.lock:
            row = self.db.execute(
                "SELECT allowed,reason,checked_at FROM repo_policy_cache WHERE repo=?",
                (repo.casefold(),),
            ).fetchone()
        if row is None or current_time - row["checked_at"] >= ttl_seconds:
            return None
        return bool(row["allowed"]), str(row["reason"])

    def cache_repository_policy(
        self,
        repo: str,
        allowed: bool,
        reason: str,
        *,
        checked_at: float | None = None,
    ) -> None:
        timestamp = time.time() if checked_at is None else checked_at
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO repo_policy_cache(repo,allowed,reason,checked_at) VALUES(?,?,?,?)",
                (repo.casefold(), int(allowed), reason, timestamp),
            )
            self.db.commit()

    def reset_for_retry(self, repo: str, issue: int, *, now: float | None = None) -> bool:
        retry_time = time.time() if now is None else now
        with self.lock:
            cursor = self.db.execute(
                "UPDATE tasks SET status='queued',next_retry_at=NULL,note='manual retry requested',updated=? "
                "WHERE repo=? AND issue=? AND status IN ('rate_limited','abstained','failed','queued') "
                "AND (next_retry_at IS NULL OR next_retry_at<=?)",
                (retry_time, repo, issue, retry_time),
            )
            self.db.commit()
            return cursor.rowcount == 1

    def retryable_tasks(self, *, now: float | None = None):
        retry_time = time.time() if now is None else now
        with self.lock:
            return self.db.execute(
                "SELECT * FROM tasks WHERE status IN ('rate_limited','abstained','failed','queued') "
                "AND (next_retry_at IS NULL OR next_retry_at<=?) ORDER BY updated",
                (retry_time,),
            ).fetchall()

    def prs_today(self) -> int:
        since = time.time() - 86400
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM tasks WHERE pr_number IS NOT NULL AND created>?", (since,)).fetchone()[0]

    def repo_in_cooldown(self, repo: str, days: int = 30) -> bool:
        since = time.time() - days * 86400
        with self.lock:
            row = self.db.execute(
                "SELECT 1 FROM tasks WHERE repo=? AND status='closed' AND pr_number IS NOT NULL "
                "AND updated>? LIMIT 1", (repo, since)).fetchone()
            return row is not None

    def save_approval_payload(self, repo: str, issue: int, payload: dict):
        encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
        self.update(repo, issue, status="awaiting_approval", approval_payload=encoded)

    def pending_approval(self, repo: str, issue: int):
        row = self.get(repo, issue)
        if row is None or row["status"] != "awaiting_approval" or not row["approval_payload"]:
            return None
        return json.loads(row["approval_payload"])

    def set_repo_cooldown(self, repo: str, reason: str, until: float):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO repo_flags(repo, reason, until) VALUES(?,?,?)",
                            (repo, reason, until))
            self.db.commit()

    def repo_flagged(self, repo: str) -> bool:
        with self.lock:
            row = self.db.execute("SELECT 1 FROM repo_flags WHERE repo=? AND until>?", (repo, time.time())).fetchone()
            return row is not None

    def seen(self, key: str) -> bool:
        with self.lock:
            return self.db.execute("SELECT 1 FROM seen WHERE key=?", (key,)).fetchone() is not None

    def mark_seen(self, key: str):
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO seen(key) VALUES(?)", (key,))
            self.db.commit()
