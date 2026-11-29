"""Offline check of the remote patch flow using a fake GitHub API and LLM."""
import asyncio

from issuepilot.config import Settings
from issuepilot.fixer import solve
from issuepilot.schemas import PatchReview


class FakeGitHub:
    def __init__(self):
        self.files = {"calc.py": "def add(a, b):\n    return a - b\n"}
        self.reads = []

    async def file_text(self, repo, path, ref=None):
        self.reads.append((repo, path, ref))
        return self.files.get(path)


class FakeLLM:
    def __init__(self):
        self.calls = 0

    async def json(self, system, user, **kwargs):
        if kwargs.get("schema") is PatchReview:
            return {"approved": True, "confidence": 0.95, "findings": []}
        self.calls += 1
        if self.calls == 1:
            return {"edits": [{"path": "calc.py", "search": "return a - b", "replace": "return a +"}],
                    "pr_title": "Fix add()", "summary": "Correct the addition result."}
        return {"edits": [{"path": "calc.py", "search": "return a - b", "replace": "return a + b"}],
                "pr_title": "Fix add()", "summary": "Correct the addition result."}


def test_solve_retries_invalid_remote_patch_then_succeeds():
    github, llm = FakeGitHub(), FakeLLM()
    settings = Settings(max_fix_attempts=3, run_tests=True)
    result = asyncio.run(solve(settings, github, llm, "owner/repo", "base-sha",
                               "add() subtracts instead of adding",
                               files=["calc.py"], brief="A Python calculator"))

    assert result.ok
    assert result.changed == ["calc.py"]
    assert "return a + b" in result.changes["calc.py"]
    assert "return a + b" in result.diff
    assert github.reads == [("owner/repo", "calc.py", "base-sha")]
    assert llm.calls == 2
