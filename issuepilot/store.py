from __future__ import annotations
import sqlite3, threading, time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
  repo TEXT, issue INTEGER, title TEXT, status TEXT, branch TEXT, fork TEXT,
  pr_number INTEGER, pr_url TEXT, rounds INTEGER DEFAULT 0, note TEXT,
  created REAL, updated REAL, PRIMARY KEY(repo, issue));
CREATE TABLE IF NOT EXISTS seen(key TEXT PRIMARY KEY);
"""


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)

    def claim(self, repo: str, issue: int, title: str = "") -> bool:
        """Atomically reserve an issue so parallel agents never collide."""
        with self.lock:
            try:
                self.db.execute("INSERT INTO tasks(repo,issue,title,status,created,updated) VALUES(?,?,?,?,?,?)",
                                (repo, issue, title, "working", time.time(), time.time()))
                self.db.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def update(self, repo: str, issue: int, **fields):
        fields["updated"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.lock:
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

    def prs_today(self) -> int:
        since = time.time() - 86400
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM tasks WHERE pr_number IS NOT NULL AND created>?", (since,)).fetchone()[0]

    def seen(self, key: str) -> bool:
        with self.lock:
            return self.db.execute("SELECT 1 FROM seen WHERE key=?", (key,)).fetchone() is not None

    def mark_seen(self, key: str):
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO seen(key) VALUES(?)", (key,))
            self.db.commit()
