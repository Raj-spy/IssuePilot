# IssuePilot — autonomous GitHub issue-fixing agents (prototype)

Connects to your GitHub account, finds open issues in reputed repos that match **your** background,
fixes them with Groq openai/gpt-oss-20b, opens PRs, and keeps talking to reviewers (reply + re-fix + push).
Many agents run in parallel (one agent = one issue, end to end).

## Architecture

```
            ┌────────────── Orchestrator (asyncio, N workers) ──────────────┐
 profile ─► │ discovery ─► claim (SQLite lock) ─► agent × N in parallel      │
            └───────────────────────────────────────────────────────────────┘
 agent:  clone ► analyze repo (brief) ► locate files (keywords+grep+LLM) ► patch (JSON search/replace)
         ► apply ► validate (syntax / optional repo tests) ► retry with error feedback (≤3)
         ► commit ► fork ► push ► PR (template-aware, AI-disclosed)
 review loop (start of every cycle): new review/inline/comment on our PRs ► triage (fix | reply | ignore)
         ► fix → commit → push → comment   (max 5 rounds per PR)
```

| Concern | Choice | Why |
|---|---|---|
| Language | Python 3.11+ asyncio | I/O-bound fan-out, great GitHub/LLM libs |
| LLM | Groq `openai/gpt-oss-20b` (configurable) | fast + cheap; JSON mode |
| GitHub | raw REST via httpx | no heavy SDK, easy rate-limit control |
| State | SQLite | atomic claims prevent two agents taking one issue; survives restarts |
| Edits | JSON search/replace + fuzzy fallback | far more reliable than diffs for small models |
| Isolation | git clone per issue, Docker image | tests of untrusted repos stay off your machine |

## Quick start

```bash
cp .env.example .env        # add GITHUB_TOKEN + GROQ_API_KEY
pip install -r requirements.txt
pytest -q                   # offline sanity tests (no network)

python -m issuepilot discover          # see what it would pick (no changes)
python -m issuepilot fix OWNER/REPO 123   # DRY RUN on one issue -> workspace/patches/*.diff
```

**Test in this order** (important):
1. Create a throwaway repo under your own account, open 3–5 small issues (typo, small bug, missing validation).
   Run `python -m issuepilot fix you/sandbox 1` with `DRY_RUN=true`, read the `.diff`.
2. Set `DRY_RUN=false`, point it at the sandbox (fork it from a second account or just use `seed_repos`), confirm
   PR creation, then leave a review comment and run `python -m issuepilot reviews` to watch it respond and push a fix.
3. Only then run `python -m issuepilot cycle` against real repos, with `MAX_PRS_PER_DAY=1–3`.

Commands: `discover`, `fix REPO N`, `cycle`, `run --interval 30`, `reviews`, `status`.

Docker: `docker build -t issuepilot . && docker run --env-file .env -v $PWD/workspace:/app/workspace issuepilot cycle`

## Guardrails built in (keep them)
- `DRY_RUN=true` by default; daily PR cap; one agent per issue (DB claim); skips issues with assignees/linked PRs.
- Skips repos whose CONTRIBUTING/README appear to restrict AI-generated contributions.
- PRs carry an AI-assistance disclosure and name you as the responsible human. **Review diffs before going live**;
  maintainers of reputed projects close low-quality bot PRs and repeat offenders get blocked.
- Token only ever used in push URLs (never logged).

## Known limits / next steps
- Llama 3.1 8B is weak at multi-file changes: expect it to skip many issues ("gave up") — that is by design.
  Upgrade path: set `GROQ_MODEL` to a larger Groq model, or add a planner/critic LLM pass.
- Groq free-tier TPM limits: lower `WORKERS` / `MAX_CONTEXT_CHARS` if you see 429 sleeps.
- Review loop is polling-based; swap to a GitHub webhook (FastAPI) for instant response.
- Add: CI-failure auto-fix (read check-run logs), embeddings repo index for large repos, dashboard UI.
