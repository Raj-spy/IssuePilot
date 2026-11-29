"""Applying LLM-proposed edits safely. Small models mangle whitespace, so matching is forgiving but strict on ambiguity."""
from __future__ import annotations

from pathlib import Path


class EditError(Exception):
    pass


def apply_edit(text: str, search: str, replace: str) -> str:
    if not search.strip():
        raise EditError("empty 'search' block")
    n = text.count(search)
    if n == 1:
        return text.replace(search, replace, 1)
    if n > 1:
        raise EditError("'search' block matches multiple places; include more surrounding lines")
    # fallback: whitespace-insensitive line-window match
    s_lines = search.strip("\n").split("\n")
    s_norm = [l.strip() for l in s_lines]
    t_lines = text.split("\n")
    k = len(s_lines)
    hits = [i for i in range(len(t_lines) - k + 1) if [l.strip() for l in t_lines[i:i + k]] == s_norm]
    if not hits:
        raise EditError("'search' block not found in file; copy the lines exactly as they appear")
    if len(hits) > 1:
        raise EditError("'search' block is ambiguous; include more context")
    i = hits[0]
    s_first, t_first = s_lines[0], t_lines[i]
    s_ind = s_first[:len(s_first) - len(s_first.lstrip())]
    t_ind = t_first[:len(t_first) - len(t_first.lstrip())]
    out = []
    for l in replace.strip("\n").split("\n"):
        out.append(t_ind + l[len(s_ind):] if l.startswith(s_ind) else l)
    return "\n".join(t_lines[:i] + out + t_lines[i + k:])


def _safe(root: Path, rel: str) -> Path:
    p = (root / rel).resolve()
    if root.resolve() not in p.parents and p != root.resolve():
        raise EditError(f"path escapes repo: {rel}")
    if ".git" in p.relative_to(root.resolve()).parts:
        raise EditError("refusing to touch .git")
    return p


def apply_changes(root: Path, data: dict) -> list[str]:
    changed: list[str] = []
    per_file: dict[str, str] = {}
    for e in data.get("edits") or []:
        rel = str(e.get("path", "")).lstrip("/")
        p = _safe(root, rel)
        if not p.is_file():
            raise EditError(f"file to edit does not exist: {rel}")
        text = per_file.get(rel) or p.read_text(encoding="utf-8", errors="replace")
        per_file[rel] = apply_edit(text, str(e.get("search", "")), str(e.get("replace", "")))
    for rel, text in per_file.items():
        _safe(root, rel).write_text(text, encoding="utf-8")
        changed.append(rel)
    for f in data.get("new_files") or []:
        rel = str(f.get("path", "")).lstrip("/")
        p = _safe(root, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(f.get("content", "")), encoding="utf-8")
        changed.append(rel)
    return changed


def apply_remote_changes(contents: dict[str, str], data: dict) -> dict[str, str]:
    """Apply edits to fetched file contents without creating a local repository copy."""
    changed: dict[str, str] = {}
    for edit in data.get("edits") or []:
        rel = _remote_path(edit.get("path", ""))
        if rel not in contents:
            raise EditError(f"file was not fetched from the repository: {rel}")
        text = changed.get(rel, contents[rel])
        changed[rel] = apply_edit(text, str(edit.get("search", "")), str(edit.get("replace", "")))

    for new_file in data.get("new_files") or []:
        rel = _remote_path(new_file.get("path", ""))
        if rel in contents or rel in changed:
            raise EditError(f"new file already exists: {rel}")
        changed[rel] = str(new_file.get("content", ""))
    return changed


def _remote_path(value: object) -> str:
    rel = str(value)
    parts = rel.split("/")
    if (not rel or rel.startswith("/") or "\\" in rel or "\x00" in rel
            or any(part in ("", ".", "..", ".git") for part in parts)):
        raise EditError(f"invalid repository path: {rel}")
    return rel
