from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = ""
    summary: str = ""
    languages: list[str] = Field(default_factory=lambda: ["Python"])
    topics: list[str] = Field(default_factory=list)
    min_stars: int = Field(default=1000, ge=0)
    max_issue_comments: int = Field(default=8, ge=0)
    labels: list[str] = Field(default_factory=lambda: ["good first issue", "help wanted"])
    seed_repos: list[str] = Field(default_factory=list)
    blocklist: list[str] = Field(default_factory=list)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
    )

    github_token: str = Field(default="", validation_alias="GITHUB_TOKEN")
    gemini_api_key: str = Field(default="", validation_alias="GEMINI_API_KEY")
    model: str = Field(default="gemini-3.8-flash", validation_alias="GEMINI_MODEL")
    review_model: str = Field(default="", validation_alias="REVIEW_MODEL")
    json_max_tokens: int = Field(default=2000, ge=1500, le=8000, validation_alias="JSON_MAX_TOKENS")
    llm_tokens_per_minute: int = Field(
        default=20000, ge=1000, validation_alias="LLM_TOKENS_PER_MINUTE"
    )
    max_repos_per_cycle: int = Field(default=8, ge=1, le=50, validation_alias="MAX_REPOS_PER_CYCLE")
    max_scored_per_cycle: int = Field(default=5, ge=1, le=50, validation_alias="MAX_SCORED_PER_CYCLE")
    dry_run: bool = Field(default=True, validation_alias="DRY_RUN")
    approval_required: bool = Field(default=True, validation_alias="APPROVAL_REQUIRED")
    auto_approve: bool = Field(default=False, validation_alias="AUTO_APPROVE")
    require_code_of_conduct: bool = Field(default=False, validation_alias="REQUIRE_CODE_OF_CONDUCT")
    max_prs_per_day: int = Field(default=3, ge=1, validation_alias="MAX_PRS_PER_DAY")
    workers: int = Field(default=3, ge=1, le=10, validation_alias="WORKERS")
    max_fix_attempts: int = Field(default=3, ge=1, le=5, validation_alias="MAX_FIX_ATTEMPTS")
    max_review_rounds: int = Field(default=5, ge=0, le=10, validation_alias="MAX_REVIEW_ROUNDS")
    max_changed_files: int = Field(default=5, ge=1, le=20, validation_alias="MAX_CHANGED_FILES")
    max_changed_lines: int = Field(default=150, ge=1, le=1000, validation_alias="MAX_CHANGED_LINES")
    min_review_confidence: float = Field(default=0.8, ge=0, le=1, validation_alias="MIN_REVIEW_CONFIDENCE")
    min_issue_age_hours: int = Field(default=24, ge=0, le=8760, validation_alias="MIN_ISSUE_AGE_HOURS")
    run_tests: bool = Field(default=False, validation_alias="RUN_TESTS")
    max_context_chars: int = Field(default=24000, ge=3000, le=100000, validation_alias="MAX_CONTEXT_CHARS")
    workspace: Path = Field(default=Path("./workspace"), validation_alias="WORKSPACE")
    db_path: Path = Field(default=Path("./issuepilot.db"), validation_alias="DB_PATH")
    allowlist_path: Path = Field(default=Path("./allowlist.yaml"), validation_alias="ALLOWLIST_PATH")
    kill_switch: str = Field(default="", validation_alias="KILL_SWITCH")
    kill_switch_file: Path | None = Field(default=None, validation_alias="KILL_SWITCH_FILE")
    profile: dict[str, Any] = Field(default_factory=dict, exclude=True)

    @field_validator("workspace", "db_path", "allowlist_path", mode="after")
    @classmethod
    def resolve_paths(cls, value: Path) -> Path:
        return value.resolve()

    @field_validator("kill_switch_file", mode="after")
    @classmethod
    def resolve_kill_switch_path(cls, value: Path | None) -> Path | None:
        return value.resolve() if value else None

    @model_validator(mode="after")
    def require_model_name(self) -> Settings:
        if not self.model.strip():
            raise ValueError("GEMINI_MODEL must not be empty")
        return self

    @classmethod
    def load(cls, profile_path: str = "profile.yaml") -> Settings:
        path = Path(profile_path)
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
        profile = ProfileConfig.model_validate(raw or {}).model_dump()
        settings = cls(profile=profile)
        settings.workspace.mkdir(parents=True, exist_ok=True)
        settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        return settings

    def validate_credentials(self) -> None:
        missing = [name for name, value in (("GITHUB_TOKEN", self.github_token),
                                             ("GEMINI_API_KEY", self.gemini_api_key)) if not value]
        if missing:
            raise SystemExit(f"Missing env vars: {', '.join(missing)} (copy .env.example to .env)")

    def validate_settings(self) -> None:
        self.validate_credentials()
        self.validate_model()

    def validate_model(self) -> None:
        model = self.model.strip()
        if not model.startswith(("gemini-", "models/gemini-")):
            raise SystemExit(
                "GEMINI_MODEL must be a Gemini model ID (for example, gemini-3.8-flash); "
                "put the API key in GEMINI_API_KEY."
            )
