"""Analyze repo -> locate files -> propose edits -> apply -> validate -> retry with feedback."""
from __future__ import annotations
import logging
from dataclasses import dataclass, field
from pathlib import Path
from .config import Settings
from .edits import EditError, apply_changes
from .llm import LLM
from . import repo as R

log = logging.getLogger("fixer")


@dataclass
class FixResult:
    ok: bool
    changed: list[str] = field(default_factory=list)
    summary: str = ""
    pr_title: str = ""
    reason: str = ""


BRIEF_SYS = ("You are a senior engineer onboarding to an unfamiliar repository. From the README, contributing guide "
             "and file list, write a compact brief (max 180 words): purpose, main directories/modules, language and "
             "style conventions, how tests are run, and rules contributors must follow.")

LOCATE_SYS = ('Extract 5-10 code-search keywords (identifiers, error strings, file names, function names) from the issue. '
              'JSON: {"keywords": ["..."]}')

PICK_SYS = ('Given an issue and candidate file paths from a repo, choose the 1-4 files most likely to need changes. '
            'Only choose paths from the list. JSON: {"files": ["path", ...]}')

PATCH_SYS = """You are a meticulous senior engineer fixing a GitHub issue in someone else's repository.
Rules:
- Make the SMALLEST correct change. No unrelated refactors, no reformatting, no new dependencies.
- Match the surrounding code style exactly.
- 'search' must be copied EXACTLY from the provided file content (same indentation), include 2-4 lines of context,
  and appear only once in the file.
- If tests clearly exist for the touched code, add or update a test in a new/edited test file.
- If you are not confident you can fix it with the given files, return empty edits and explain in give_up_reason.
Return JSON:
{"reasoning": "<short>", "edits": [{"path": "...", "search": "...", "replace": "..."}],
 "new_files": [{"path": "...", "content": "..."}], "pr_title": "<imperative, <70 chars>",
 "summary": "<2-4 sentences describing the change for the PR body>", "give_up_reason": ""}"""


async def analyze(llm: LLM, root: Path) -> str:
    docs = ""
    for name in ("README.md", "README.rst", "CONTRIBUTING.md", ".github/CONTRIBUTING.md"):
        t = R.read(root, name, 2500)
        if t:
            docs += f"\n## {name}\n{t}"
    files = "\n".join(R.list_files(root)[:300])
    return await llm.chat(BRIEF_SYS, f"{docs}\n\n## Files\n{files}", max_tokens=400)


async def locate(llm: LLM, root: Path, issue_text: str) -> list[str]:
    kws = (await llm.json(LOCATE_SYS, issue_text[:3000], max_tokens=200)).get("keywords", [])
    cands = R.grep_candidates(root, [str(k) for k in kws], limit=15)
    if not cands:
        return []
    pick = await llm.json(PICK_SYS, f"ISSUE:\n{issue_text[:2500]}\n\nCANDIDATES:\n" + "\n".join(cands), max_tokens=200)
    files = [f for f in pick.get("files", []) if f in cands][:4]
    return files or cands[:3]


def _render(root: Path, files: list[str], budget: int) -> str:
    per = max(3000, budget // max(1, len(files)))
    return "\n\n".join(f"=== FILE: {f} ===\n{R.read(root, f, per)}" for f in files)


async def solve(s: Settings, llm: LLM, root: Path, task: str, *, files: list[str] | None = None,
                brief: str | None = None) -> FixResult:
    """`task` = issue text, or reviewer feedback (+ context) when iterating on an existing PR."""
    brief = brief or await analyze(llm, root)
    files = files or await locate(llm, root, task)
    if not files:
        return FixResult(False, reason="could not locate relevant files")
    feedback = ""
    for attempt in range(1, s.max_fix_attempts + 1):
        await R.git(root, "reset", "--hard", "HEAD")
        await R.git(root, "clean", "-fd")
        prompt = (f"REPO BRIEF:\n{brief}\n\nTASK:\n{task[:3500]}\n\n{_render(root, files, s.max_context_chars)}"
                  + (f"\n\nYOUR PREVIOUS ATTEMPT FAILED: {feedback}\nFix that and try again." if feedback else ""))
        try:
            data = await llm.json(PATCH_SYS, prompt, max_tokens=3000, temperature=0.1 + 0.1 * attempt)
        except ValueError as e:
            feedback = str(e)
            continue
        if not data.get("edits") and not data.get("new_files"):
            return FixResult(False, reason=data.get("give_up_reason") or "model produced no changes")
        try:
            changed = apply_changes(root, data)
        except EditError as e:
            feedback = f"edit could not be applied: {e}"
            log.info("attempt %d: %s", attempt, feedback)
            continue
        err = await R.validate(root, changed, s.run_tests)
        if err:
            feedback = err
            log.info("attempt %d validation failed: %s", attempt, err[:200])
            continue
        return FixResult(True, changed, data.get("summary", ""), data.get("pr_title", "Fix issue"))
    return FixResult(False, reason=f"no valid patch after {s.max_fix_attempts} attempts: {feedback[:300]}")
