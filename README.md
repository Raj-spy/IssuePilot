# IssuePilot

IssuePilot is a Python command-line agent that discovers GitHub issues, proposes focused fixes, creates pull requests,
and processes reviewer feedback. It uses GitHub APIs to inspect and modify repositories; it does **not** clone or
checkout target repositories.

IssuePilot is a prototype, not an unattended production service. In remote mode it performs lightweight syntax checks
on supported file types, but does not run repository tests. Pull request CI and a responsible human review are
expected to validate every change.

## Architecture

```mermaid
flowchart TD
    Operator[Operator / CLI] --> Settings[Settings and profile]
    Settings --> Orchestrator[Async orchestrator]
    Settings --> Store[(SQLite task and feedback state)]
    Orchestrator --> Discovery[Issue discovery]
    Discovery --> GitHub[GitHub REST API]
    Discovery --> LLM[Gemini API]
    Orchestrator --> Workers[Bounded issue workers]
    Workers --> Store
    Workers --> GitHub
    Workers --> Fixer[Remote analysis and patcher]
    Fixer --> GitHub
    Fixer --> LLM
    Fixer --> Checks[In-memory syntax checks]
    Checks --> Decision{DRY_RUN?}
    Decision -- Yes --> Diff[Save patch under workspace/patches]
    Decision -- No --> GitData[GitHub Git Data API]
    GitData --> Fork[User fork branch and commit]
    Fork --> PR[Pull request]
    PR --> CI[Repository pull request CI]
    PR --> ReviewLoop[Polling review loop]
    ReviewLoop --> Store
    ReviewLoop --> GitHub
    ReviewLoop --> LLM
    ReviewLoop --> GitData
```

### Main components

| Component | Responsibility |
|---|---|
| CLI and settings | Loads environment variables and [profile.yaml](./profile.yaml); exposes the commands below. |
| Discovery | Searches repositories and open issues, checks contribution-policy documents, and ranks issues against the profile. |
| Safety policy | Enforces repository allowlisting, kill switch, policy-document checks, issue eligibility, patch limits, and write authorization. |
| Orchestrator | Runs bounded issue workers, enforces the configured PR cap, coordinates approvals and review cycles, and records outcomes. |
| GitHub client | Uses GitHub REST and Git Data APIs for search, file reads, refs, commits, forks, pull requests, and comments; writes require the safety guard. |
| Fixer | Builds a repository brief, searches for candidate files, asks the LLM for a JSON patch, applies it in memory, runs deterministic scope checks, and asks for an adversarial review. |
| SQLite store | Tracks issue claims, task status, pending approval payloads, PR metadata, review rounds, and feedback already processed. |
| Review processor | Polls open PRs, triages new feedback, and stages follow-up commits or text responses for approval by default. |
| Gemini client | Sends discovery, patch, PR-description, and review-triage requests to the configured Gemini model. |

### Issue-to-PR flow

```mermaid
sequenceDiagram
    actor User
    participant CLI
    participant Agent as Orchestrator / agent
    participant DB as SQLite
    participant GH as GitHub API
    participant LLM as Gemini API
    participant CI as Repository CI

    User->>CLI: fix OWNER/REPO ISSUE
    CLI->>GH: Read issue and repository default branch
    CLI->>DB: Claim issue (unique repo + issue)
    Agent->>GH: Read contributing docs, root tree, and code-search results
    Agent->>LLM: Request brief, relevant files, and patch JSON
    Agent->>GH: Fetch only selected file contents
    Agent->>LLM: Propose edits using fetched content
    Agent->>Agent: Apply edits; deterministic scope and syntax checks
    Agent->>LLM: Adversarial review of proposed diff
    alt DRY_RUN=true
        Agent->>DB: Record dry_run_done
        Agent->>User: Save unified diff under workspace/patches
    else DRY_RUN=false
        Agent->>DB: Store pending changes by default
        User->>CLI: approve OWNER/REPO#ISSUE
        CLI->>GH: Create fork branch, commit, and pull request
        GH->>CI: Run repository-configured pull request checks
    end
```

### Review-feedback flow

At the start of each `cycle`, IssuePilot checks known open PRs:

1. Fetches reviews, inline comments, and conversation comments.
2. Uses the SQLite `seen` table to ignore feedback items already processed.
3. Asks the LLM to classify new feedback as `fix`, `reply`, or `ignore`.
4. For `fix`, fetches the PR's changed files and head commit, generates a patch, and stages it for approval by default.
5. For `reply`, stages the proposed response for approval by default. For `ignore`, records the feedback as seen.
6. Stops automatic code-update rounds at `MAX_REVIEW_ROUNDS`. In explicitly enabled autonomous mode, code updates and replies can be published without per-action approval.

The review process is polling-based. It does not currently consume webhooks or monitor CI failures.

For the detailed control boundaries and operating procedures, see [Safety Model](./docs/SAFETY.md) and
[Operator Runbook](./docs/RUNBOOK.md). The ranked implementation gaps are tracked in [Repository Audit](./docs/AUDIT.md).

## Remote repository model

IssuePilot does not run `git clone`, `git checkout`, or repository test commands. It:

1. Searches code through GitHub's code-search endpoint.
2. Fetches only selected file contents into memory.
3. Creates Git blobs, a tree, and a commit through GitHub's Git Data API.
4. Creates a branch on a fork and opens a pull request.

`WORKSPACE` is used for local dry-run diffs, not repository clones. Remote validation consists of Python syntax, JSON,
and YAML checks on changed content. Other checks and the repository's full test suite are left to PR CI.

## Setup

Requirements: Python 3.11+, a GitHub token, and a Gemini API key.

In PowerShell:

```powershell
Copy-Item .env.example .env
notepad .env
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pytest -q
```

Set `GITHUB_TOKEN` and `GEMINI_API_KEY` in `.env`. The token needs permission to read the target repository and to create
commits on a fork and open pull requests. Keep `.env` private and never commit credentials.

IssuePilot also reads developer skills, topics, repository seeds, labels, and blocklists from [profile.yaml](./profile.yaml).

## Commands

| Command | Behavior |
|---|---|
| `python -m issuepilot discover` | Search and rank issues. Read-only; does not create patches or PRs. |
| `python -m issuepilot fix OWNER/REPO 123` | Work on one issue. Writes a local diff in dry-run mode or creates a PR in live mode. |
| `python -m issuepilot approve OWNER/REPO#123` | Publish a prepared PR or reviewer action after inspecting it. Requires `DRY_RUN=false` and repository authorization. |
| `python -m issuepilot cycle` | Process PR feedback, discover issues, and run agents for fresh candidates. |
| `python -m issuepilot run --interval 30` | Repeat cycles, sleeping the specified number of minutes between cycles. |
| `python -m issuepilot reviews` | Process reviewer feedback on tracked open PRs once. |
| `python -m issuepilot status` | Show task state and any recorded PR URL. |

### Safe operating sequence

1. Keep `DRY_RUN=true` and run `python -m issuepilot fix OWNER/REPO 123`.
2. Inspect the generated diff under `workspace/patches`.
3. Before allowing writes, confirm maintainer opt-in and add the repository to `allowlist.yaml` with `maintainer_opt_in: true`. The checked-in allowlist is empty, so repositories are not authorized by default.
4. Set `DRY_RUN=false` and keep `APPROVAL_REQUIRED=true`, then run `fix` on a fresh issue. IssuePilot saves a diff and PR preview and stores a pending approval; it does not publish yet.
5. Inspect both files under `workspace/patches`, then run `python -m issuepilot approve OWNER/REPO#ISSUE`. This performs GitHub writes after rechecking authorization and policy documents.
6. Check `python -m issuepilot status` for the resulting PR URL, then monitor that PR's CI and human review.
7. Use `cycle` or `run` only after verifying single-issue behavior; those commands can act on discovered issues automatically.

Unattended publication requires all of these explicit opt-ins: the repository entry has `autonomous: true`,
`APPROVAL_REQUIRED=false`, and `DRY_RUN=false`. This removes the per-action human approval gate and is not recommended.

`discover` is always read-only. The `[mode]` banner reflects the configured mode for commands that can perform work.

## Configuration

Environment variables are loaded from `.env`. Defaults are defined in [config.py](./issuepilot/config.py); the profile
defaults are in [profile.yaml](./profile.yaml).

| Variable | Default | Description |
|---|---:|---|
| `GITHUB_TOKEN` | — | GitHub API authentication. Required except for `status`. |
| `GEMINI_API_KEY` | — | Gemini Developer API authentication. Required except for `status`. |
| `GEMINI_MODEL` | `gemini-3.8-flash` | Gemini model used for discovery and agent decisions. |
| `DRY_RUN` | `true` | When true, save a diff without creating a fork branch or PR. |
| `APPROVAL_REQUIRED` | `true` | Stage proposed PRs and reviewer actions for a human `approve` command. |
| `REQUIRE_CODE_OF_CONDUCT` | `false` | Require a CODE_OF_CONDUCT document in addition to the repository's contribution policy. |
| `MAX_PRS_PER_DAY` | `3` | Maximum PR count allowed by the local store's rolling 24-hour check. |
| `WORKERS` | `3` | Maximum issue agents running concurrently. |
| `MAX_REPOS_PER_CYCLE` | `8` | Maximum repositories checked during a discovery cycle. |
| `MAX_SCORED_PER_CYCLE` | `5` | Maximum eligible issues sent to the model for scoring per cycle. |
| `MAX_FIX_ATTEMPTS` | `3` | Patch-generation and validation attempts per task. |
| `MAX_REVIEW_ROUNDS` | `5` | Maximum automatic code-update rounds per PR. |
| `MAX_CONTEXT_CHARS` | `24000` | Approximate character budget for selected file contents. |
| `LLM_TOKENS_PER_MINUTE` | `20000` | Local pacing budget; set it within the quota for your Gemini model and account. |
| `RUN_TESTS` | `false` | Deprecated in remote mode; repository tests are not run locally. |
| `WORKSPACE` | `./workspace` | Local output directory for dry-run diffs. |
| `DB_PATH` | `./issuepilot.db` | SQLite state database. |
| `ALLOWLIST_PATH` | `./allowlist.yaml` | YAML policy file; live writes require maintainer opt-in for the repository. |
| `KILL_SWITCH` | `false` | Set to `true` or to an existing sentinel-file path to disable guarded GitHub writes. |
| `KILL_SWITCH_FILE` | — | Optional existing file whose presence disables guarded GitHub writes. |
| `MIN_ISSUE_AGE_HOURS` | `24` | Minimum issue age before an issue is eligible. |
| `MIN_REVIEW_CONFIDENCE` | `0.8` | Minimum adversarial-review confidence for a patch to pass. |
| `MAX_CHANGED_FILES` | `5` | Maximum number of files allowed in a proposed patch. |
| `MAX_CHANGED_LINES` | `150` | Maximum number of changed lines allowed in a proposed patch. |
| `REVIEW_MODEL` | — | Optional model override for adversarial patch review. |

Example explicit maintainer opt-in:

```yaml
repositories:
  owner/repo:
    maintainer_opt_in: true
    autonomous: false
```

## State and task outcomes

The SQLite `tasks` table uses `(repo, issue)` as its unique key. Common statuses are `working`, `queued`, `skipped`,
`failed`, `dry_run_done`, `pr_open`, `merged`, and `closed`. Pending approval payloads are persisted locally so the
`approve` command can publish the reviewed patch. The `seen` table deduplicates PR feedback.

Current behavior to be aware of:

- Existing task rows are treated as already claimed. Failed, skipped, queued, and dry-run tasks are not automatically
  retried; manually re-running one requires resetting its stored task record.
- A task queued by the PR cap is not automatically resumed when capacity becomes available.
- The PR cap is calculated from stored task creation times in a rolling 24-hour window, not GitHub's PR creation time.
- SQLite is suitable for a single local process, not a distributed worker deployment.

## Safety and limitations

- Dry-run is enabled by default and the allowlist starts empty. Setting `DRY_RUN=false` alone does not authorize
  writes: the repository must have maintainer opt-in, the kill switch must be inactive, and writes require explicit
  approval unless autonomous mode is deliberately enabled.
- Patch guards are deterministic but heuristic: imports, dependency manifests, CI/config paths, credentials, unsafe
  operations, test weakening, and oversized changes are restricted. A guard may reject a legitimate fix; it is not a
  substitute for sandboxed execution or security review.
- Discovery's AI-contribution policy check is a text-pattern filter, not a definitive policy interpretation.
- A contribution guide is required; a code of conduct is optional by default. Set `REQUIRE_CODE_OF_CONDUCT=true` to require one too.
- LLM output is untrusted input. Edits are path-checked, must match fetched content unambiguously, and are validated only
  for supported file syntax before commit.
- No repository code is executed locally. CI may still run code in the pull request according to the target repository's
  workflow configuration; review the target's contribution policy and CI before enabling live mode.
- GitHub and Gemini rate limits can make discovery or issue processing slow.
- Repository policy results are cached locally for 24 hours; discovery checks at most 8 repositories and scores at
  most 5 eligible issues per cycle by default. GitHub rate-limit responses pause and retry a bounded number of times;
  persistent limits stop the current cycle for a later retry instead of continuing to issue requests.
- Results depend on GitHub code-search coverage, LLM quality, available file context, and the target repository's CI.
- The review loop polls instead of using webhooks; there is no dashboard, distributed queue, or automatic CI-failure fixer.

## Docker

Build and run the CLI with the same environment variables:

```powershell
docker build -t issuepilot .
docker run --rm --env-file .env -v "${PWD}/workspace:/app/workspace" issuepilot status
```

The workspace mount persists local dry-run diffs. SQLite persistence is controlled separately by `DB_PATH`; mount its
parent directory as well if the database must survive container removal.
