"""Review loop: read new reviewer comments / @mentions on our PRs, reply, fix, push again."""
from __future__ import annotations
import logging
from .fixer import solve
from . import repo as R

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
            items.append((f"inline-{c['id']}", f"[inline on {c['path']}] @{c['user']['login']}: {c['body']}\n"
                                              f"diff context:\n{c.get('diff_hunk', '')[-500:]}"))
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
            pr = await gh.get_pr(repo, n)
            if pr["state"] != "open":
                store.update(repo, issue, status="merged" if pr.get("merged") else "closed")
                log.info("[%s PR#%d] now %s", repo, n, "merged" if pr.get("merged") else "closed")
                continue
            items = _collect(me, await gh.pr_reviews(repo, n), await gh.pr_review_comments(repo, n),
                             await gh.issue_comments(repo, n))
            new = [(k, v) for k, v in items if not store.seen(f"{repo}#{n}:{k}")]
            if not new:
                continue
            feedback = "\n\n".join(v for _, v in new)
            log.info("[%s PR#%d] %d new feedback items", repo, n, len(new))
            decision = await llm.json(TRIAGE_SYS, f"PR title: {pr['title']}\n\nFEEDBACK:\n{feedback[:4000]}", max_tokens=400)
            action, reply = decision.get("action", "ignore"), (decision.get("reply") or "").strip()

            if action == "fix" and t["rounds"] < s.max_review_rounds:
                root = orch.workdir(repo, issue)
                branch = t["branch"]
                fork_url = f'https://x-access-token:{s.github_token}@github.com/{t["fork"]}.git'
                if not (root / ".git").exists():
                    await R.clone(fork_url, root, branch=branch, depth=50)
                    me_info = await gh.me()
                    await R.git(root, "config", "user.name", me_info.get("name") or me)
                    await R.git(root, "config", "user.email", f'{me_info["id"]}+{me}@users.noreply.github.com')
                files = [f["filename"] for f in await gh.pr_files(repo, n) if f["status"] != "removed"][:4]
                task = (f"You previously opened PR '{pr['title']}' for issue #{issue}. The reviewers said:\n{feedback}\n\n"
                        "Update the code to address the feedback.")
                res = await solve(s, llm, root, task, files=files)
                if res.ok and not s.dry_run:
                    await R.git(root, "add", "-A")
                    await R.git(root, "commit", "-m", f"Address review feedback: {res.pr_title}")
                    await R.run(["git", "push", fork_url, f"HEAD:{branch}"], cwd=root)
                    msg = f"{reply}\n\nI pushed an update: {res.summary}" if reply else f"Thanks for the review. I pushed an update: {res.summary}"
                    await gh.comment(repo, n, msg)
                    store.update(repo, issue, rounds=t["rounds"] + 1)
                elif res.ok:
                    log.info("[%s PR#%d] DRY RUN: would push fix touching %s", repo, n, res.changed)
                else:
                    await gh.comment(repo, n, reply or "Thanks for the feedback. I couldn't produce a safe update automatically, so I'll leave this for follow-up.") if not s.dry_run else None
            elif action == "reply" and reply and not s.dry_run:
                await gh.comment(repo, n, reply)
            for k, _ in new:
                store.mark_seen(f"{repo}#{n}:{k}")
        except Exception:  # noqa: BLE001
            log.exception("[%s PR#%d] review pass failed", repo, n)
