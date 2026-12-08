from __future__ import annotations

import argparse
import asyncio
import logging

from .config import Settings
from .discovery import discover
from .github import GitHubRateLimitError
from .orchestrator import Orchestrator
from .reviewer import review_pass


def main() -> None:
    ap = argparse.ArgumentParser("issuepilot", description="Autonomous GitHub issue-fixing agents")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("discover", help="list issues that match your profile (no changes made)")
    f = sub.add_parser("fix", help="solve ONE specific issue (best way to test)")
    f.add_argument("repo"), f.add_argument("issue", type=int)
    approval = sub.add_parser("approve", help="publish a prepared task after human review")
    approval.add_argument("task_id", help="task identifier OWNER/REPO#ISSUE")
    retry = sub.add_parser("retry", help="retry an eligible failed or deferred issue")
    retry.add_argument("repo", nargs="?")
    retry.add_argument("issue", nargs="?", type=int)
    retry.add_argument("--all-retryable", action="store_true",
                       help="retry all tasks whose retry time has arrived")
    cycle = sub.add_parser("cycle", help="one full cycle: reviews -> discovery -> parallel fixes")
    cycle.add_argument("--yes-live", action="store_true",
                       help="acknowledge live processing of discovered issues")
    r = sub.add_parser("run", help="run cycles forever")
    r.add_argument("--interval", type=int, default=30, help="minutes between cycles")
    r.add_argument("--yes-live", action="store_true",
                   help="acknowledge live processing of discovered issues")
    sub.add_parser("reviews", help="process reviewer feedback on open PRs once")
    sub.add_parser("status", help="show all tasks")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    if a.cmd == "retry":
        if a.all_retryable and (a.repo is not None or a.issue is not None):
            ap.error("retry --all-retryable cannot be combined with repo/issue")
        if not a.all_retryable and (a.repo is None or a.issue is None):
            ap.error("retry requires OWNER/REPO ISSUE or --all-retryable")

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    s = Settings.load()
    if a.cmd != "status":
        s.validate_settings()
    if not s.dry_run and a.cmd in {"cycle", "run"} and not a.yes_live:
        raise SystemExit(
            "Live cycle/run requires explicit confirmation: pass --yes-live after reviewing the risks."
        )
    mode = "DRY RUN (no GitHub writes)" if s.dry_run else (
        "LIVE (allowlist + approval gates apply; PRs are not automatic)"
    )
    model_label = s.model if s.model.strip().startswith(("gemini-", "models/gemini-")) else "<invalid>"
    print(f"[mode] {mode} | model={model_label} | workers={s.workers}")
    if not s.dry_run and a.cmd in {"cycle", "run"}:
        print("[safety] Live discovery acknowledged with --yes-live; repository allowlist and approval gates still apply.")

    async def go():
        o = Orchestrator(s)
        try:
            if a.cmd == "discover":
                for c in await discover(s, o.gh, o.llm, store=o.store):
                    print(f"{c.score:>4.0f}/10  {c.repo}#{c.number}  {c.title}\n          {c.url}\n          {c.reason}")
            elif a.cmd == "fix":
                await o.fix_one(a.repo, a.issue)
            elif a.cmd == "approve":
                await o.approve(a.task_id)
            elif a.cmd == "retry":
                if a.all_retryable:
                    await o.retry_all()
                else:
                    await o.retry_one(a.repo, a.issue)
            elif a.cmd == "cycle":
                await o.cycle()
            elif a.cmd == "run":
                await o.forever(a.interval)
            elif a.cmd == "reviews":
                await review_pass(o)
            elif a.cmd == "status":
                for t in o.store.all():
                    print(f"{t['status']:<14} {t['repo']}#{t['issue']}  PR={t['pr_url'] or '-'}  rounds={t['rounds']}  {t['note'] or ''}")
        except GitHubRateLimitError as e:
            wait = max(60, round(e.retry_after or 0))
            raise SystemExit(
                "GitHub rate limit persisted; stopped discovery without further requests. "
                f"Wait at least {wait}s before rerunning; search throttles may persist beyond Retry-After."
            ) from e
        finally:
            await o.close()

    try:
        asyncio.run(go())
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
