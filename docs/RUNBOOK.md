# Operator Runbook

This runbook covers the current local prototype. Do not use unattended mode for production work.

## Initial setup

1. Copy `.env.example` to `.env` and set `GITHUB_TOKEN` and `GEMINI_API_KEY`.
2. Keep `DRY_RUN=true`, `APPROVAL_REQUIRED=true`, and `WORKERS=1` while evaluating.
3. Install dependencies and run the local test suite:

   ```powershell
   python -m pip install -r requirements.txt
   python -m pytest -q
   ```

4. Inspect candidates without creating patches:

   ```powershell
   python -m issuepilot discover
   ```

## Prepare and publish a change

1. Try one issue in dry-run mode:

   ```powershell
   python -m issuepilot fix OWNER/REPO 123
   ```

2. Review `workspace/patches/OWNER__REPO-123.diff`. Do not publish a patch you have not understood.
3. Confirm repository maintainer opt-in, then add an entry to `allowlist.yaml`:

   ```yaml
   repositories:
     OWNER/REPO:
       maintainer_opt_in: true
       autonomous: false
   ```

4. Set `DRY_RUN=false`, keep `APPROVAL_REQUIRED=true`, and run `fix` on a fresh issue. Inspect the new diff and PR
   preview under `workspace/patches`.
5. Publish only after review:

   ```powershell
   python -m issuepilot approve OWNER/REPO#123
   python -m issuepilot status
   ```

6. Monitor PR checks and perform normal human review. CI is not monitored or remediated by IssuePilot.

An issue is claimed once in the local database. Failed, skipped, queued, and dry-run tasks are not automatically
retried, and a pending approval has no expiry or conflict detection. Do not manually edit the database as a routine
recovery mechanism.

## Stop writes

Set `KILL_SWITCH=true` in the environment or `.env`, or create the configured `KILL_SWITCH_FILE`. The process checks
this before guarded write requests. Stop the running process as well if immediate cessation is required; the switch
cannot cancel a request already sent.

## Incident handling

- **Unexpected or incorrect patch:** Do not approve it. Keep dry-run enabled, inspect the diff, and preserve the local
  database and logs for investigation.
- **Unexpected PR:** Close or update it manually in GitHub, activate the kill switch, and review `python -m issuepilot
  status` plus the local database before restarting the agent.
- **Authentication or rate-limit errors:** Verify token permissions and GitHub API limits. Retries are bounded and
  there is no automated recovery command.
- **Disk pressure:** The remote workflow does not clone target repositories. Review `WORKSPACE` and the local database
  location for generated files and accumulated state.

Never put credentials in issue text, repository files, prompts, diffs, or committed configuration. Treat the local
SQLite database, `.env`, and workspace output as sensitive operator data.
