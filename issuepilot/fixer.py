"""Analyze and edit selected files using GitHub APIs without cloning repositories."""
from __future__ import annotations
import difflib
import logging
from dataclasses import dataclass, field
from .config import Settings
from .edits import EditError, apply_remote_changes
from .github import GitHub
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
    changes: dict[str, str] = field(default_factory=dict)
    diff: str = ""


BRIEF_SYS = ("You are a senior engineer onboarding to an unfamiliar repository. From the README, contributing guide "
             "and root file list, write a compact brief (max 180 words): purpose, main directories/modules, language "
             "and style conventions, how tests are run, and rules contributors must follow.")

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
- Repository tests cannot be run in this remote workflow; the PR's CI will validate the change.
- If you are not confident you can fix it with the given files, return empty edits and explain in give_up_reason.
Return JSON:
{"reasoning": "<short>", "edits": [{"path": "...", "search": "...", "replace": "..."}],
 "new_files": [{"path": "...", "content": "..."}], "pr_title": "<imperative, <70 chars>",
 "summary": "<2-4 sentences describing the change for the PR body>", "give_up_reason": ""}"""


async def analyze(gh: GitHub, llm: LLM, repo: str, ref: str) -> str:
    docs = ""
    for name in ("README.md", "README.rst", "CONTRIBUTING.md", ".github/CONTRIBUTING.md"):
        text = await gh.file_text(repo, name, ref=ref)
        if text:
            docs += f"\n## {name}\n{text[:2500]}"
    commit = await gh.get_commit(repo, ref)
    tree = await gh.get_tree(repo, commit["tree"]["sha"])
    files = "\n".join(item["path"] for item in tree.get("tree", [])[:300])
    return await llm.chat(BRIEF_SYS, f"{docs}\n\n## Root files\n{files}", max_tokens=400)


async def locate(gh: GitHub, llm: LLM, repo: str, issue_text: str) -> list[str]:
    result = await llm.json(LOCATE_SYS, issue_text[:3000], max_tokens=200)
    keywords = result.get("keywords", [])
    matches = await gh.search_code(repo, [str(k) for k in keywords])
    candidates = list(dict.fromkeys(item["path"] for item in matches))[:15]
    if not candidates:
        return []
    pick = await llm.json(PICK_SYS, f"ISSUE:\n{issue_text[:2500]}\n\nCANDIDATES:\n" +
                          "\n".join(candidates), max_tokens=200)
    files = [path for path in pick.get("files", []) if path in candidates][:4]
    return files or candidates[:3]


def _render(contents: dict[str, str], budget: int) -> str:
    per = max(3000, budget // max(1, len(contents)))
    return "\n\n".join(f"=== FILE: {path} ===\n{text[:per]}" for path, text in contents.items())


def _diff(original: dict[str, str], updated: dict[str, str]) -> str:
    chunks = []
    for path, after in updated.items():
        before = original.get(path, "")
        chunks.extend(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                           fromfile=f"a/{path}" if path in original else "/dev/null",
                                           tofile=f"b/{path}", n=3))
    return "".join(chunks)


async def solve(s: Settings, gh: GitHub, llm: LLM, repo: str, ref: str, task: str, *,
                files: list[str] | None = None, brief: str | None = None) -> FixResult:
    """`task` is an issue or reviewer feedback; only selected file contents are fetched."""
    brief = brief or await analyze(gh, llm, repo, ref)
    files = files or await locate(gh, llm, repo, task)
    if not files:
        return FixResult(False, reason="could not locate relevant files through GitHub code search")

    original: dict[str, str] = {}
    for path in files[:4]:
        text = await gh.file_text(repo, path, ref=ref)
        if text is None:
            return FixResult(False, reason=f"selected file no longer exists at {ref}: {path}")
        original[path] = text

    if s.run_tests:
        log.warning("RUN_TESTS is ignored in remote mode; repository CI will validate the PR")

    feedback = ""
    for attempt in range(1, s.max_fix_attempts + 1):
        prompt = (f"REPO BRIEF:\n{brief}\n\nTASK:\n{task[:3500]}\n\n{_render(original, s.max_context_chars)}"
                  + (f"\n\nYOUR PREVIOUS ATTEMPT FAILED: {feedback}\nFix that and try again." if feedback else ""))
        try:
            data = await llm.json(PATCH_SYS, prompt, max_tokens=3000, temperature=0.1 + 0.1 * attempt)
        except ValueError as e:
            feedback = str(e)
            continue
        if not data.get("edits") and not data.get("new_files"):
            return FixResult(False, reason=data.get("give_up_reason") or "model produced no changes")

        try:
            changes = apply_remote_changes(original, data)
            for path in (data.get("new_files") or []):
                name = str(path.get("path", ""))
                if name not in original and await gh.file_text(repo, name, ref=ref) is not None:
                    raise EditError(f"new file already exists in repository: {name}")
        except EditError as e:
            feedback = f"edit could not be applied: {e}"
            log.info("attempt %d: %s", attempt, feedback)
            continue

        err = R.validate_contents(changes)
        if err:
            feedback = err
            log.info("attempt %d validation failed: %s", attempt, err[:200])
            continue
        return FixResult(True, list(changes), data.get("summary", ""),
                         data.get("pr_title", "Fix issue"), changes=changes,
                         diff=_diff(original, changes))
    return FixResult(False, reason=f"no valid patch after {s.max_fix_attempts} attempts: {feedback[:300]}")
