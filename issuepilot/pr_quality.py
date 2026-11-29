"""Deterministic title and pull-request description checks."""
from __future__ import annotations

import html
import re

REQUIRED_SECTIONS = (
    "Linked issue", "Problem", "Root cause", "Fix", "Alternatives considered",
    "Testing", "Risk and compatibility", "Reviewer notes", "AI disclosure",
)
BANNED_PHRASES = (
    "this pr fixes an issue", "improves code quality", "various changes", "as per the issue",
)
_SECRET = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})\b"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
)


def build_pr_description(*, repo: str, issue: int, issue_url: str, issue_title: str, issue_body: str,
                         title: str, summary: str, paths: list[str], model: str,
                         human_approved: bool, autonomous: bool) -> str:
    safe_title = html.escape(issue_title.replace("\n", " ")[:300])
    safe_report = html.escape(issue_body.replace("\r", " ").replace("\n", " ")[:700])
    safe_summary = html.escape(summary.replace("\r", " ").replace("\n", " ")[:700])
    file_list = "\n".join(f"- `{path.replace('`', '')}`" for path in paths)
    if human_approved:
        approval = "A human operator reviewed and approved this prepared change before publication."
    elif autonomous:
        approval = "This repository explicitly opted into autonomous publication; this run did not collect human approval."
    else:
        approval = "This description is a preview and must be approved before publication."
    body = f"""## Linked issue
Fixes #{issue} — [{repo}#{issue}]({issue_url})

## Problem
Issue title: {safe_title}

Issue report (not independently reproduced): {safe_report or "No issue body was provided."}

## Root cause
The issue was not reproduced in an isolated test environment. Root cause is therefore not independently established.

## Fix
Proposed change summary (LLM-generated and not independently verified): {safe_summary or "No summary was provided."}

Files changed:
{file_list}

## Alternatives considered
No alternative implementation was experimentally evaluated. This proposal is limited to the files listed above.

## Testing
In-memory syntax checks passed for supported changed file types. Repository tests and linters were not run locally;
pull request CI has not yet been observed.

## Risk and compatibility
Compatibility, runtime behavior, and performance impact have not been independently measured. Review the diff and CI
results before merging.

## Reviewer notes
Please inspect each changed file listed in the Fix section. Verify the proposed behavior against the issue report and
confirm the repository's required checks pass.

## AI disclosure
Prepared with an AI agent using model `{html.escape(model)}`. {approval}
The human operator is responsible for review and may request changes or ask that automation stop."""
    validate_pr_description(title, body, paths, issue)
    return body


def validate_pr_description(title: str, body: str, paths: list[str], issue: int) -> None:
    if not title.strip() or len(title) > 71:
        raise ValueError("PR title must be 1-71 characters")
    if title.strip().casefold() in {"fix", "fix bug", "fix issue", "update", "changes"}:
        raise ValueError("PR title is too generic")
    missing = [section for section in REQUIRED_SECTIONS if f"## {section}" not in body]
    if missing:
        raise ValueError(f"PR description is missing sections: {', '.join(missing)}")
    if f"Fixes #{issue}" not in body:
        raise ValueError("PR description does not link the expected issue")
    if any(phrase in body.casefold() for phrase in BANNED_PHRASES):
        raise ValueError("PR description contains a banned filler phrase")
    if any(path not in body for path in paths):
        raise ValueError("PR description does not mention every changed file")
    if "not run locally" not in body.casefold() or "not yet been observed" not in body.casefold():
        raise ValueError("PR description must accurately disclose unrun tests and pending CI")
    if _SECRET.search(title + "\n" + body):
        raise ValueError("PR description appears to contain a credential")
