# Decisions

## 2026-11-29: Keep shared history unchanged when removing the database backup

- **Decision:** Remove `issuepilot.db.bak` from the current tree and index, but do not rewrite or force-push `origin/main`.
- **Alternatives:** Rewrite the shared branch to purge all prior copies, or retain the backup in the current tree.
- **Reason:** The backup contains task and reviewer-feedback data, but the branch tracks `origin/main`; rewriting published history can disrupt collaborators. The operator selected keeping history unchanged.
- **Consequence:** Existing commits still contain the backup. Coordinate a separate repository-wide history purge if removing historical copies is required.

## 2026-11-29: Empty repository allowlist

- **Decision:** Start with no repositories authorized for live writes. Each entry must explicitly state maintainer opt-in and whether unattended PR creation is allowed.
- **Alternatives:** Preserve the previous behavior of allowing any discovered public repository.
- **Reason:** No verified maintainer opt-ins were provided. Allowing live writes without them would be unsafe.
- **Consequence:** Issue processing can still create local dry-run diffs, but live branch/PR writes remain blocked until a repository is explicitly configured.

## 2026-11-29: Require policy documents for live eligibility

- **Decision:** Fail closed when required contribution policy or code-of-conduct documents are missing, unreadable, or contain replacement characters; also reject an explicit AI-contribution prohibition.
- **Alternatives:** Treat missing documents as neutral or rely on repository README text only.
- **Reason:** Missing policy cannot prove maintainer consent for automated contributions.
- **Consequence:** Some otherwise permissive repositories will need their maintainers to publish clear policy documents before being eligible.

## 2026-11-29: Approval before publishing

- **Decision:** Default to approval-required; only an explicit per-repository autonomous opt-in can bypass task approval.
- **Alternatives:** Automatically open PRs for every allowlisted repository.
- **Reason:** Human review is the safer default for an agent that modifies third-party projects.
- **Consequence:** A prepared task must be explicitly approved before remote branch or PR writes.
