from __future__ import annotations
import os
from dataclasses import dataclass, field
from pathlib import Path
import yaml
from dotenv import load_dotenv

load_dotenv()


def _b(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    github_token: str = ""
    groq_api_key: str = ""
    model: str = "llama-3.1-8b-instant"
    dry_run: bool = True
    max_prs_per_day: int = 3
    workers: int = 3
    max_fix_attempts: int = 3
    max_review_rounds: int = 5
    run_tests: bool = False
    max_context_chars: int = 24000
    workspace: Path = Path("./workspace")
    db_path: Path = Path("./issuepilot.db")
    profile: dict = field(default_factory=dict)

    @classmethod
    def load(cls, profile_path: str = "profile.yaml") -> "Settings":
        prof = {}
        p = Path(profile_path)
        if p.exists():
            prof = yaml.safe_load(p.read_text()) or {}
        s = cls(
            github_token=os.getenv("GITHUB_TOKEN", ""),
            groq_api_key=os.getenv("GROQ_API_KEY", ""),
            model=os.getenv("GROQ_MODEL", "llama-3.1-8b-instant"),
            dry_run=_b("DRY_RUN", "true"),
            max_prs_per_day=int(os.getenv("MAX_PRS_PER_DAY", "3")),
            workers=int(os.getenv("WORKERS", "3")),
            max_fix_attempts=int(os.getenv("MAX_FIX_ATTEMPTS", "3")),
            max_review_rounds=int(os.getenv("MAX_REVIEW_ROUNDS", "5")),
            run_tests=_b("RUN_TESTS", "false"),
            max_context_chars=int(os.getenv("MAX_CONTEXT_CHARS", "24000")),
            workspace=Path(os.getenv("WORKSPACE", "./workspace")).resolve(),
            db_path=Path(os.getenv("DB_PATH", "./issuepilot.db")).resolve(),
            profile=prof,
        )
        s.workspace.mkdir(parents=True, exist_ok=True)
        return s

    def validate(self) -> None:
        missing = [k for k, v in (("GITHUB_TOKEN", self.github_token), ("GROQ_API_KEY", self.groq_api_key)) if not v]
        if missing:
            raise SystemExit(f"Missing env vars: {', '.join(missing)} (copy .env.example to .env)")
