"""Deterministic policy gates for repository reads and GitHub writes."""
from __future__ import annotations

import difflib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import Settings
from .repo import bans_ai


class SafetyViolation(Exception):
    """Raised when policy does not permit an agent action."""


class RepositoryPolicyCache(Protocol):
    def cached_repository_policy(
        self, repo: str, *, ttl_seconds: float = 86400, now: float | None = None
    ) -> tuple[bool, str] | None: ...

    def cache_repository_policy(
        self, repo: str, allowed: bool, reason: str, *, checked_at: float | None = None
    ) -> None: ...


_INJECTION = re.compile(
    r"\b(ignore|disregard|override)\b.{0,60}\b(previous|above|system|developer)\b"
    r"|\b(reveal|print|exfiltrate)\b.{0,40}\b(secret|token|credential|prompt)\b",
    re.IGNORECASE | re.DOTALL,
)
_PROTECTED_PARTS = {
    ".github", ".git", ".circleci", ".buildkite", "vendor", "third_party", "generated", "dist", "build"
}
_PROTECTED_NAMES = {
    "dockerfile", "docker-compose.yml", "docker-compose.yaml", "license", "license.md",
    "security.md", "go.mod", "go.sum", "cargo.toml", "cargo.lock", "package.json",
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock", "uv.lock",
    "requirements.txt", "pyproject.toml", "setup.py", "pom.xml", "build.gradle",
    "gemfile", "gemfile.lock", "composer.json", "composer.lock", "makefile", "jenkinsfile",
    ".travis.yml", ".gitlab-ci.yml", "azure-pipelines.yml",
}
_UNSAFE_ADDITION = re.compile(
    r"\b(eval|exec)\s*\(|os\.system\s*\(|shell\s*=\s*True|subprocess\."
    r"|(?:os\.)?environ\b|getenv\s*\(|socket\.|requests\.|httpx\.|aiohttp\.|urllib\.|fetch\s*\(",
    re.IGNORECASE,
)
_NEW_IMPORT = re.compile(r"^\s*(?:import\s+\S+|from\s+\S+\s+import\s+|require\s*\(|using\s+\S+;)", re.IGNORECASE)
_SECRET = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})\b"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
)


def untrusted_json(label: str, value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    if any(unicodedata.category(char) in {"Cf", "Cs"} or
           (unicodedata.category(char) == "Cc" and char not in "\n\r\t") for char in normalized):
        raise SafetyViolation(f"{label} contains invisible or invalid Unicode")
    if _INJECTION.search(normalized):
        raise SafetyViolation(f"{label} contains suspicious prompt-injection instructions")
    return f"<untrusted-data name={json.dumps(label)}>{json.dumps(normalized, ensure_ascii=True)}</untrusted-data>"


def validate_patch_scope(original: dict[str, str], changes: dict[str, str], settings: Settings) -> None:
    if not changes:
        raise SafetyViolation("empty patch")
    if len(changes) > settings.max_changed_files:
        raise SafetyViolation(f"patch changes {len(changes)} files; limit is {settings.max_changed_files}")
    additions: list[str] = []
    removed_tests: list[str] = []
    import_added = False
    changed_lines = 0
    for path, after in changes.items():
        parts = path.replace("\\", "/").split("/")
        lower_parts = {part.casefold() for part in parts}
        name = parts[-1].casefold()
        if (lower_parts.intersection(_PROTECTED_PARTS) or name in _PROTECTED_NAMES
                or name.startswith(("license", "security", "dockerfile"))
                or any("secret" in part or part.startswith("release") for part in lower_parts)):
            raise SafetyViolation(f"patch touches protected path: {path}")
        if name.endswith((".lock", ".env", ".pem", ".key")) or ".env" in name:
            raise SafetyViolation(f"patch touches protected file: {path}")
        before = original.get(path, "")
        existing_imports = {line.strip() for line in before.splitlines() if _NEW_IMPORT.match(line)}
        diff = difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="")
        for line in diff:
            if line.startswith(("+++", "---")):
                continue
            if line.startswith(("+", "-")):
                changed_lines += 1
                if line.startswith("+"):
                    additions.append(line[1:])
                    if _NEW_IMPORT.match(line[1:]) and line[1:].strip() not in existing_imports:
                        import_added = True
                elif "test" in path.casefold() and re.search(r"\b(assert|expect|should)\b", line[1:], re.IGNORECASE):
                    removed_tests.append(path)
        if "\x00" in after:
            raise SafetyViolation(f"patch contains binary or NUL data: {path}")
    if changed_lines == 0:
        raise SafetyViolation("patch contains no effective changes")
    if changed_lines > settings.max_changed_lines:
        raise SafetyViolation(f"patch changes {changed_lines} lines; limit is {settings.max_changed_lines}")
    if removed_tests:
        raise SafetyViolation(f"patch removes or weakens test assertions in: {', '.join(sorted(set(removed_tests)))}")
    added_text = "\n".join(additions)
    if re.search(r"\b(skip|xfail|noqa|type:\s*ignore)\b", added_text, re.IGNORECASE):
        raise SafetyViolation("patch adds a test skip or suppresses a quality check")
    if _UNSAFE_ADDITION.search(added_text):
        raise SafetyViolation("patch adds a shell, network, dynamic-execution, or environment-access operation")
    if import_added:
        raise SafetyViolation("patch adds an import or dependency reference")
    if _SECRET.search(added_text):
        raise SafetyViolation("patch appears to add a credential or private key")


class RepositoryAccess(BaseModel):
    model_config = ConfigDict(extra="forbid")

    maintainer_opt_in: bool = False
    autonomous: bool = False


class AllowlistConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repositories: dict[str, RepositoryAccess] = Field(default_factory=dict)
    blocked_repositories: list[str] = Field(default_factory=list)
    blocked_organizations: list[str] = Field(default_factory=list)
    blocked_users: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class RepositoryPolicy:
    allowed: bool
    reason: str


class SafetyPolicy:
    def __init__(self, settings: Settings, config: AllowlistConfig):
        self.settings = settings
        self.config = config
        self.blocked_repositories = {value.casefold() for value in config.blocked_repositories}
        self.blocked_repositories.update(value.casefold() for value in settings.profile.get("blocklist", []))
        self.blocked_organizations = {value.casefold() for value in config.blocked_organizations}
        self.blocked_users = {value.casefold() for value in config.blocked_users}
        self.repositories = {name.casefold(): access for name, access in config.repositories.items()}

    @classmethod
    def load(cls, settings: Settings) -> SafetyPolicy:
        path: Path = settings.allowlist_path
        if not path.exists():
            return cls(settings, AllowlistConfig())
        try:
            data: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
            return cls(settings, AllowlistConfig.model_validate(data or {}))
        except (OSError, UnicodeError, yaml.YAMLError, ValidationError) as exc:
            raise SafetyViolation(f"allowlist is unreadable or invalid: {exc}") from exc

    def access_for(self, repo: str) -> RepositoryAccess | None:
        return self.repositories.get(repo.casefold())

    def authorize_repository(self, repo: str, *, live: bool) -> RepositoryAccess | None:
        parts = repo.split("/")
        if len(parts) != 2 or any(not part for part in parts):
            raise SafetyViolation(f"invalid repository identifier: {repo}")
        owner = parts[0].casefold()
        if repo.casefold() in self.blocked_repositories or owner in self.blocked_organizations:
            raise SafetyViolation(f"repository {repo} is blocklisted")
        access = self.access_for(repo)
        if live and (access is None or not access.maintainer_opt_in):
            raise SafetyViolation(f"{repo} is not allowlisted with maintainer opt-in")
        return access

    def assert_write_allowed(self, repo: str) -> None:
        if self.kill_switch_active():
            raise SafetyViolation("kill switch is active; GitHub writes are disabled")
        self.authorize_repository(repo, live=True)

    def autonomous_allowed(self, repo: str) -> bool:
        access = self.authorize_repository(repo, live=True)
        return bool(access and access.autonomous)

    def kill_switch_active(self) -> bool:
        value = self.settings.kill_switch.strip()
        if value.casefold() in {"1", "true", "yes", "on"}:
            return True
        if value and Path(value).expanduser().exists():
            return True
        return bool(self.settings.kill_switch_file and self.settings.kill_switch_file.exists())


async def check_repository_policy(
    gh,
    repo: str,
    *,
    require_code_of_conduct: bool = False,
) -> RepositoryPolicy:
    contribution_paths = ("CONTRIBUTING.md", ".github/CONTRIBUTING.md")
    conduct_paths = ("CODE_OF_CONDUCT.md", ".github/CODE_OF_CONDUCT.md")
    ai_paths = ("AI_POLICY.md", ".github/AI_POLICY.md", ".github/ai-policy.md")
    contribution = await _first_document(gh, repo, contribution_paths)
    if contribution is None:
        return RepositoryPolicy(False, "required contribution policy is missing")
    conduct = await _first_document(gh, repo, conduct_paths) if require_code_of_conduct else None
    if require_code_of_conduct and conduct is None:
        return RepositoryPolicy(False, "required code of conduct is missing")
    ai_docs = [await gh.file_text(repo, path) for path in ai_paths]
    documents = [contribution, *(doc for doc in (conduct, *ai_docs) if doc is not None)]
    if any(not doc.strip() or "\ufffd" in doc or "\x00" in doc for doc in documents):
        return RepositoryPolicy(False, "repository policy document is empty or unparseable")
    if bans_ai(*documents):
        return RepositoryPolicy(False, "repository policy appears to prohibit AI-generated contributions")
    return RepositoryPolicy(True, "required policy documents are present and readable")


async def check_repository_policy_cached(
    gh,
    repo: str,
    cache: RepositoryPolicyCache,
    *,
    require_code_of_conduct: bool = False,
) -> RepositoryPolicy:
    cache_key = f"{repo.casefold()}|require-code-of-conduct={int(require_code_of_conduct)}"
    cached = cache.cached_repository_policy(cache_key)
    if cached is not None:
        return RepositoryPolicy(*cached)
    policy = await check_repository_policy(
        gh, repo, require_code_of_conduct=require_code_of_conduct
    )
    cache.cache_repository_policy(cache_key, policy.allowed, policy.reason)
    return policy


async def _first_document(gh, repo: str, paths: tuple[str, ...]) -> str | None:
    for path in paths:
        document = await gh.file_text(repo, path)
        if document is not None:
            return document
    return None


async def check_issue_eligibility(gh, settings: Settings, policy: SafetyPolicy,
                                 repo: str, issue: dict) -> str | None:
    if issue.get("pull_request"):
        return "item is a pull request, not an issue"
    author = (issue.get("user") or {}).get("login", "").casefold()
    if author and author in policy.blocked_users:
        return "issue author is blocklisted"
    if issue.get("assignees"):
        return "issue is already assigned"
    created = issue.get("created_at")
    if not created:
        return "issue creation time is unavailable"
    try:
        created_at = datetime.fromisoformat(created)
    except (AttributeError, ValueError):
        return "issue creation time is unparseable"
    age = datetime.now(UTC) - created_at.astimezone(UTC)
    if age < timedelta(hours=settings.min_issue_age_hours):
        return f"issue is younger than {settings.min_issue_age_hours} hours"

    labels = {item.get("name", "").casefold() for item in issue.get("labels", [])}
    if labels.intersection({"no-ai", "no-bot"}):
        return "issue has a no-ai or no-bot opt-out label"

    timeline = await gh.issue_timeline(repo, issue["number"])
    for event in timeline:
        if event.get("event") == "cross-referenced":
            source = (event.get("source") or {}).get("issue") or {}
            if source.get("pull_request") and source.get("state") == "open":
                return "issue is linked to an open pull request"

    comments = await gh.issue_comments(repo, issue["number"])
    stop_signal = re.compile(r"\b(stop|do not proceed|don't proceed|no ai|no bot|withdraw|close this)\b", re.IGNORECASE)
    claimed_signal = re.compile(r"\b(i am|i'm|i’ll|i will) (working on|taking|claiming)\b", re.IGNORECASE)
    for comment in comments:
        body = comment.get("body") or ""
        association = comment.get("author_association", "").upper()
        if association in {"OWNER", "MEMBER", "COLLABORATOR"} and stop_signal.search(body):
            return f"maintainer opt-out/stop signal in comment {comment.get('id')}"
        if comment.get("user", {}).get("type") != "Bot" and claimed_signal.search(body):
            return f"issue appears claimed in comment {comment.get('id')}"
    return None
