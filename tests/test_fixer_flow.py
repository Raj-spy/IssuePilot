"""Offline end-to-end check of the fix loop with a scripted fake LLM and a real local git repo."""
import asyncio, subprocess
from issuepilot.config import Settings
from issuepilot.fixer import solve


class FakeLLM:
    def __init__(self):
        self.calls = 0

    async def chat(self, *a, **k):
        return "brief"

    async def json(self, system, user, **k):
        if "keywords" in system:
            return {"keywords": ["add", "calc"]}
        if "choose the 1-4 files" in system:
            return {"files": ["calc.py"]}
        self.calls += 1
        if self.calls == 1:  # first attempt: broken syntax -> validator must reject
            return {"edits": [{"path": "calc.py", "search": "return a - b", "replace": "return a +"}],
                    "pr_title": "x", "summary": "x"}
        return {"edits": [{"path": "calc.py", "search": "return a - b", "replace": "return a + b"}],
                "pr_title": "Fix add()", "summary": "add() now adds."}


def test_solve_retries_then_succeeds(tmp_path):
    sh = lambda *c: subprocess.run(c, cwd=tmp_path, check=True, capture_output=True)
    sh("git", "init", "-q")
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    sh("git", "add", "-A")
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    s = Settings(max_fix_attempts=3, workspace=tmp_path)
    res = asyncio.run(solve(s, FakeLLM(), tmp_path, "add() subtracts instead of adding"))
    assert res.ok and res.changed == ["calc.py"]
    assert "return a + b" in (tmp_path / "calc.py").read_text()
