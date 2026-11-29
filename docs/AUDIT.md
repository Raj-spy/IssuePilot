# IssuePilot Repository Audit

**Scope:** IssuePilot application, project tests, runtime configuration, packaging, and tracked repository files.
Downloaded repositories under `workspace/` are data, not application source, and are excluded.

**Assessment:** Hardened prototype, not production-ready. The controls listed as implemented below reduce accidental writes, but they do not replace sandboxed validation, reliable recovery, CI monitoring, or operational controls.

## Ranked findings

| Severity | Finding | Current status |
|---|---|---|
| Critical | No sandboxed test or lint execution, issue reproduction requirement, or CI-result gate before/during publication. | Remote mode checks only selected syntax and performs an LLM review. Repository tests run after PR creation; CI failures are not monitored or remediated. |
| High | Patch-scope rules are heuristic rather than a complete security boundary. | Path, change-size, import, secret-pattern, unsafe-operation, and test-weakening checks exist, but can miss obfuscated behavior and reject legitimate changes. |
| High | Remote writes and approval operations are not fully idempotent or resumable. | Branch names are randomized, partial failures can leave remote state behind, and concurrent/retried approval can duplicate work. No retry/resume/abandon workflow exists. |
| High | Quotas and task recovery do not match production semantics. | State transitions and approval payload persistence exist, but quotas use local SQLite timestamps, queued work is not automatically resumed, and no GitHub-derived or per-repository limits exist. |
| High | GitHub API integration lacks pagination, ETag caching, and a circuit breaker. | Some endpoints request one page; retries are bounded, but rate-limit handling and failure isolation are incomplete. |
| High | Review processing is polling-based and CI failures are not part of the feedback loop. | Approval payloads are persisted, but webhook delivery, durable action retries, CI monitoring, and close/escalation behavior are absent. |
| High | LLM usage has no task/day token or cost budget. | Typed schemas and bounded patch retries exist; token/cost tracking and hard usage ceilings do not. |
| Medium | Repository contribution-policy checks are heuristic. | Required documents are checked and common AI-prohibition phrases are screened, but policy meaning cannot be reliably determined by text matching. |
| Medium | Test coverage remains insufficient for production behavior. | `python -m pytest -q` currently passes 26 tests, including safety, store, PR-quality, and GitHub helper cases; fault injection and end-to-end live-write/approval tests remain incomplete. |
| Medium | Supply-chain, CI, and runtime hardening are incomplete. | No dependency lock, CI quality/security gates, strict type checking, comprehensive security scanning, or verified non-root container execution is in place. |
| Medium | Historical repository hygiene issue remains. | `.gitignore` is repaired and the tracked database backup is removed from the current tree, but historical commits still contain it by user decision. |
| Low | Operator docs need final operational detail. | README now describes current safeguards and approval flow; dedicated safety/runbook documentation and recovery procedures remain incomplete. |
| Medium | Quality/security tooling and supply-chain controls are absent. | No lockfile, CI workflow, strict type checking, linter, security scanner, coverage gate, or non-root Docker user is configured. |
| Medium | Repository hygiene is unsafe. | `.gitignore` contains a PowerShell script rather than plain patterns. `issuepilot.db.bak` is tracked and contains task-history data; it appears in prior commits. |
| Low | Operator-facing docs do not yet define deterministic rules, decision records, or recovery runbooks. | README explains the prototype and remote flow but lacks policy matrix, state machine, operational recovery, and security model details. |

## Immediate data hygiene

- Replace `.gitignore` with plain patterns, including `.env`, databases, backups, caches, virtual environments, and `workspace/`.
- Remove `issuepilot.db.bak` from the working tree and tracked files. The file contains task and reviewer-feedback state, not just an empty placeholder.
- The backup is present in multiple commits. Purging it from history requires rewriting local commit IDs; coordinate with any remote collaborators before pushing rewritten history. Do not silently force-push.
- Keep the active `issuepilot.db` local and ignored; do not publish user/repository activity state.

## Numbered implementation plan

1. **Repository hygiene and audit trail:** repair ignore rules, remove the tracked backup, add short decision and security documents, and record any history rewrite constraints.
2. **Fail-closed write safety:** introduce typed configuration and allowlist/blocklist policy, fail-closed contribution-policy checks, task age/claim/opt-out checks, a kill switch checked at every write boundary, and default approval-required behavior. Add focused guard tests.
3. **Patch safety and prompt boundaries:** define strict Pydantic LLM schemas, untrusted-data delimiters, deterministic patch validation, protected-path/dependency/size checks, test-strengthening checks, secret scanning, and a PR diff policy gate. Add tests for every deterministic rejection.
4. **Task durability and GitHub resilience:** add a versioned state machine and migrations, idempotent/resumable task operations, retry/resume/abandon/approve commands, API pagination/backoff/jitter/circuit breaking, and GitHub-derived quota checks.
5. **Validation and PR quality:** add issue reproduction/abstention, isolated validation only when a safe sandbox runtime is available, adversarial reviewer pass, confidence thresholds, strict PR title/body linter, CI-status tracking, and safe close/escalation behavior.
6. **Observability and delivery hardening:** structured correlated logs, append-only write audit, metrics/health/status, pinned dependencies, non-root Docker, CI checks, security scanning, and expanded fault-injection/coverage tests.
7. **Operator documentation and final review:** update the README as a runbook; add architecture, safety, decisions, and runbook docs; validate diagrams and static exports; self-review twice and report verified gaps without claiming production readiness prematurely.

## Implemented safeguards and remaining safe defaults

- Dry-run is on by default, the repository allowlist is empty, human approval is required by default, and guarded writes require a configured allowlist and inactive kill switch.
- Keep these defaults. Do not enable unattended publication: production validation, idempotent recovery, quotas, monitoring, and operational controls are still missing.
- Do not force-push rewritten history. If the tracked database backup must be purged remotely, use a coordinated history rewrite after confirming the target remote and collaborators.
- Do not run external repository tests without a disposable sandbox that has no credentials, no network, resource limits, and a read-only source mount.
