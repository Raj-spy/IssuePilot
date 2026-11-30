# Safety Model

IssuePilot is a prototype. Its safeguards reduce unintended writes, but they do not establish that a patch is correct
or safe to merge. Keep a human responsible for reviewing every diff, PR, and CI result.

## Write authorization

The default configuration is fail-closed:

- `DRY_RUN=true` prevents GitHub writes and saves a local patch.
- `allowlist.yaml` contains no authorized repositories by default.
- `APPROVAL_REQUIRED=true` stages proposed PRs and reviewer actions for an explicit `approve` command.
- Every guarded GitHub write checks the repository allowlist and kill switch.

Live operations require `DRY_RUN=false`, an allowlisted repository with `maintainer_opt_in: true`, and an inactive kill
switch. With approval required, the operator must inspect the saved diff and PR preview before running
`python -m issuepilot approve OWNER/REPO#ISSUE`. Unattended publication additionally requires
`autonomous: true` for that repository and `APPROVAL_REQUIRED=false`; do not enable this for routine use.

The kill switch is `KILL_SWITCH=true`, a `KILL_SWITCH` value pointing to an existing sentinel file, or an existing
`KILL_SWITCH_FILE`. It is checked at guarded write boundaries. It does not undo writes already completed or guarantee
that a request already in flight is cancelled.

## Input and patch controls

Issue text, repository documents, source files, and reviewer comments are treated as untrusted model input. Structured
LLM results are validated against strict schemas. The fixer applies deterministic checks for file and line limits,
protected paths, obvious secrets, unsafe operations, added imports, and test weakening, then requests an adversarial
review and enforces a confidence threshold.

These are heuristic checks, not a sandbox or a complete security analysis. They can miss disguised behavior and reject
benign patches. No target repository code or tests are run locally. PR CI runs only after a PR exists, and IssuePilot
does not currently monitor CI results.

Repository policy checks require readable contribution and conduct documents and screen for common AI prohibition
phrases. This is not a legal or semantic interpretation of a repository's policy. Issue eligibility checks include
age, assignment, opt-out labels, linked open PRs, maintainer stop comments, and apparent claims, but are not a guarantee
that a task is unclaimed or welcome.

## Operational limits

- SQLite state is local to one installation; it is not a distributed queue or durable audit service.
- Approval payloads, including proposed changes, are persisted in the local database. Protect the database and backups.
- Repository policy results are cached locally for 24 hours. GitHub rate-limit retries are bounded and honor retry
  headers; persistent throttling stops the current discovery/review cycle. Pagination, ETag caching, and a general
  circuit breaker are still incomplete.
- There is no sandboxed validation, CI failure recovery, append-only write audit, or reliable retry/resume workflow.
- Do not enable unattended publication or treat model review as a substitute for human code review.
