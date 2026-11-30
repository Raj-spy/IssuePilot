"""Review loop: read new reviewer comments / @mentions on our PRs, reply, fix, push again."""
from __future__ import annotations

import json
import logging
import re
import time

from .fixer import solve
from .github import GitHubRateLimitError
from .safety import SafetyViolation, check_repository_policy_cached, untrusted_json
from .schemas import ReviewDecision

log = logging.getLogger("reviewer")

TRIAGE_SYS = ("You are the author of a pull request answering reviewer feedback. Decide what to do.\n"
              'JSON: {"action": "fix" | "reply" | "ignore", "reply": "<short, polite, specific message to post>"}\n'
              "fix = feedback asks for a code change you can make. reply = a question or discussion needing words only. "
              "ignore = bot noise, thanks/LGTM, or nothing actionable. Never argue; if unsure, ask a clarifying question.")


def _collect(me: str, reviews, inline, convo) -> list[tuple[str, str]]:
    items = []
    for r in reviews:
        if r["user"]["login"] != me and r.get("body"):
            items.append((f"review-{r['id']}", f"[review: {r['state']}] @{r['user']['login']}: {r['body']}"))
    for c in inline:
        if c["user"]["login"] != me:
            inline_text = (f"[inline on {c['path']}] @{c['user']['login']}: {c['body']}\n"
                           f"diff context:\n{c.get('diff_hunk', '')[-500:]}")
            items.append((f"inline-{c['id']}", inline_text))
    for c in convo:
        if c["user"].get("type") != "Bot" and "I pushed an update:" not in (c.get("body") or ""):
            items.append((f"comment-{c['id']}", f"[comment] @{c['user']['login']}: {c['body']}"))

    return items


async def review_pass(orch) -> None:
    s, gh, llm, store = orch.s, orch.gh, orch.llm, orch.store
    me = (await gh.me())["login"]
    for t in store.open_prs():
        repo, issue, n = t["repo"], t["issue"], t["pr_number"]
        try:
            orch.safety.authorize_repository(repo, live=False)
            if store.repo_flagged(repo) or store.repo_in_cooldown(repo):
                log.info("[%s PR#%d] skipped: repository is in cooldown", repo, n)
                continue
            policy = await check_repository_policy_cached(
                gh, repo, store, require_code_of_conduct=s.require_code_of_conduct
            )
            if not policy.allowed:
                log.info("[%s PR#%d] skipped: %s", repo, n, policy.reason)
                continue
            pr = await gh.get_pr(repo, n)
            if pr["state"] != "open":
                store.update(repo, issue, status="merged" if pr.get("merged") else "closed")
                if not pr.get("merged"):
                    store.set_repo_cooldown(repo, "previous agent PR was closed", time.time() + 30 * 86400)
                log.info("[%s PR#%d] now %s", repo, n, "merged" if pr.get("merged") else "closed")
                continue
            items = _collect(me, await gh.pr_reviews(repo, n), await gh.pr_review_comments(repo, n),
                             await gh.issue_comments(repo, n))
            new = [(k, v) for k, v in items if not store.seen(f"{repo}#{n}:{k}")]
            if not new:
                continue
            stop_signal = re.compile(r"\b(stop|do not proceed|don't proceed|no ai|no bot|withdraw)\b", re.IGNORECASE)
            stop_comment = next((comment for comment in await gh.issue_comments(repo, n)
                                 if comment.get("author_association", "").upper()
                                 in {"OWNER", "MEMBER", "COLLABORATOR"}
                                 and stop_signal.search(comment.get("body") or "")), None)
            if stop_comment:
                store.set_repo_cooldown(repo, f"maintainer stop signal in PR comment {stop_comment.get('id')}",
                                        time.time() + 30 * 86400)
                log.warning("[%s PR#%d] writes paused for 30 days after maintainer stop signal", repo, n)
                continue
            feedback = "\n\n".join(v for _, v in new)
            log.info("[%s PR#%d] %d new feedback items", repo, n, len(new))
            prompt = json.dumps({
                "pull_request_title": untrusted_json("pull request title", pr["title"]),
                "feedback": untrusted_json("review feedback", feedback[:4000]),
            })
            decision = await llm.json(TRIAGE_SYS, prompt, schema=ReviewDecision, max_tokens=400)
            action, reply = decision.get("action", "ignore"), (decision.get("reply") or "").strip()

            if action == "fix" and t["rounds"] < s.max_review_rounds:
                branch = t["branch"]
                files = [f["filename"] for f in await gh.pr_files(repo, n) if f["status"] != "removed"][:4]
                task = (f"You previously opened PR '{pr['title']}' for issue #{issue}. The reviewers said:\n{feedback}\n\n"
                        "Update the code to address the feedback.")
                head_repo = pr["head"]["repo"]["full_name"]
                head_sha = pr["head"]["sha"]
                res = await solve(s, gh, llm, head_repo, head_sha, task, files=files)
                if res.ok and s.dry_run:
                    log.info("[%s PR#%d] DRY RUN: remote patch prepared for %s", repo, n, res.changed)
                    continue
                if res.ok and not (orch.safety.autonomous_allowed(repo) and not s.approval_required):
                    store.save_approval_payload(repo, issue, {
                        "action": "update_pr", "head_repo": head_repo, "head_sha": head_sha,
                        "branch": branch, "pr_number": n, "changes": res.changes,
                        "summary": res.summary, "reply": reply,
                    })
                    log.info("[%s PR#%d] review update awaits human approval", repo, n)
                    continue
                if res.ok:
                    await gh.commit_files(head_repo, head_sha, branch,
                                          f"Address review feedback: {res.pr_title}", res.changes,
                                          create_branch=False, policy_repo=repo)
                    msg = f"{reply}\n\nI pushed an update: {res.summary}" if reply else f"Thanks for the review. I pushed an update: {res.summary}"
                    await gh.comment(repo, n, msg)
                    store.update(repo, issue, rounds=t["rounds"] + 1)
                else:
                    log.info("[%s PR#%d] no safe patch generated: %s", repo, n, res.reason)
                    continue
            elif action == "reply" and reply:
                if s.dry_run:
                    continue
                if not (orch.safety.autonomous_allowed(repo) and not s.approval_required):
                    store.save_approval_payload(repo, issue, {
                        "action": "comment", "pr_number": n, "reply": reply,
                    })
                    log.info("[%s PR#%d] reply awaits human approval", repo, n)
                    continue
                await gh.comment(repo, n, reply)
            for k, _ in new:
                store.mark_seen(f"{repo}#{n}:{k}")
        except GitHubRateLimitError:
            raise
        except SafetyViolation as e:
            log.warning("[%s PR#%d] blocked by safety policy: %s", repo, n, e)
        except Exception:
            log.exception("[%s PR#%d] review pass failed", repo, n)
