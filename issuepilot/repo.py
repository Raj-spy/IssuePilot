"""Local repo plumbing: git, file tree, keyword search, validation."""
from __future__ import annotations
import asyncio, json, logging, os, re, shutil, stat
from pathlib import Path

log = logging.getLogger("repo")

SKIP_DIRS = {".git", "node_modules", "vendor", "dist", "build", "__pycache__", ".venv", "venv", ".tox",
             ".next", "target", ".idea", ".vscode", "site-packages", "third_party"}
TEXT_EXT = {".py", ".go", ".js", ".ts", ".tsx", ".jsx", ".java", ".rs", ".rb", ".sh", ".yml", ".yaml", ".json",
            ".toml", ".md", ".rst", ".txt", ".cfg", ".ini", ".tf", ".c", ".h", ".cpp", ".cs", ".php", ".html",
            ".css", ".dockerfile", ".mk"}


class CmdError(Exception):
    pass


async def run(args: list[str], cwd: Path | None = None, timeout: int = 300, check: bool = True) -> str:
    # NOTE: log only args[0:2]; push URLs may contain tokens.
    log.debug("run %s", " ".join(args[:2]))
    p = await asyncio.create_subprocess_exec(*args, cwd=cwd, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        raise CmdError(f"timeout: {' '.join(args[:2])}")
    text = out.decode("utf-8", "replace")
    if check and p.returncode != 0:
        raise CmdError(f"{' '.join(args[:2])} failed ({p.returncode}): {text[-800:]}")
    return text


def _force_rm(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)  # git marks some files read-only on Windows
    func(path)


async def clone(url: str, dest: Path, branch: str | None = None, depth: int = 1):
    if dest.exists():
        shutil.rmtree(dest, onerror=_force_rm)
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "clone", "--depth", str(depth), "--single-branch"]
    if branch:
        cmd += ["--branch", branch]
    await run(cmd + [url, str(dest)], timeout=600)


async def git(root: Path, *args: str, check: bool = True) -> str:
    return await run(["git", *args], cwd=root, check=check)


def list_files(root: Path, limit: int = 3000) -> list[str]:
    out: list[str] = []
    for p in root.rglob("*"):
        if len(out) >= limit:
            break
        rel = p.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts) or not p.is_file():
            continue
        if p.suffix.lower() in TEXT_EXT or p.name in {"Dockerfile", "Makefile", "Jenkinsfile"}:
            out.append(str(rel))
    return sorted(out)


def read(root: Path, rel: str, max_chars: int = 12000) -> str:
    try:
        t = (root / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return t if len(t) <= max_chars else t[:max_chars] + "\n...[truncated]..."


def grep_candidates(root: Path, keywords: list[str], limit: int = 15) -> list[str]:
    kws = [k.lower() for k in keywords if len(k) > 2][:12]
    if not kws:
        return []
    scored: list[tuple[int, str]] = []
    for rel in list_files(root):
        score = sum(3 for k in kws if k in rel.lower())
        try:
            p = root / rel
            if p.stat().st_size < 250_000:
                body = p.read_text(encoding="utf-8", errors="ignore").lower()
                score += sum(min(body.count(k), 5) for k in kws)
        except OSError:
            continue
        if score:
            scored.append((score, rel))
    scored.sort(reverse=True)
    return [r for _, r in scored[:limit]]


def detect_test_cmd(root: Path) -> list[str] | None:
    if (root / "pytest.ini").exists() or (root / "tests").is_dir() or (root / "pyproject.toml").exists():
        return ["python", "-m", "pytest", "-x", "-q"]
    if (root / "go.mod").exists():
        return ["go", "test", "./..."]
    if (root / "package.json").exists():
        return ["npm", "test", "--silent"]
    return None


async def validate(root: Path, changed: list[str], run_tests: bool) -> str | None:
    """Cheap, safe checks always; the repo's own test suite only when enabled (use Docker!)."""
    for rel in changed:
        p = root / rel
        if not p.is_file():
            continue
        if rel.endswith(".py"):
            try:
                compile(p.read_text(encoding="utf-8"), rel, "exec")
            except (SyntaxError, ValueError) as e:
                return f"Syntax error in {rel}: {e}"
        elif rel.endswith(".json"):
            try:
                json.loads(p.read_text())
            except ValueError as e:
                return f"Invalid JSON in {rel}: {e}"
        elif rel.endswith((".yml", ".yaml")):
            import yaml
            try:
                list(yaml.safe_load_all(p.read_text()))
            except yaml.YAMLError as e:
                return f"Invalid YAML in {rel}: {e}"
    if run_tests:
        cmd = detect_test_cmd(root)
        if cmd:
            try:
                await run(cmd, cwd=root, timeout=600)
            except CmdError as e:
                return f"Tests failed:\n{str(e)[-1500:]}"
    return None


AI_BAN = re.compile(
    r"(no|not accept|don'?t accept|do not accept|prohibit\w*|ban\w*|forbid\w*|disallow\w*|will be closed)"
    r"[^.\n]{0,60}(\bai\b|\bllm\b|copilot|chatgpt|gpt|generated by (an )?(ai|tool)|ai-generated|machine-generated)",
    re.I)


def bans_ai(*docs: str | None) -> bool:
    return any(d and AI_BAN.search(d) for d in docs)
