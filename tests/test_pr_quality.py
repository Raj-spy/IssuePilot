import pytest

from issuepilot.pr_quality import build_pr_description, validate_pr_description


def test_generated_pr_description_is_specific_and_discloses_validation():
    body = build_pr_description(
        repo="owner/repo", issue=42, issue_url="https://github.com/owner/repo/issues/42",
        issue_title="Handle empty tokenizer input", issue_body="Calling tokenize('') raises IndexError.",
        title="parser: handle empty input in tokenize()", summary="Return an empty token list.",
        paths=["src/parser.py", "tests/test_parser.py"], model="test-model",
        human_approved=True, autonomous=False,
    )
    assert "Fixes #42" in body
    assert "src/parser.py" in body and "tests/test_parser.py" in body
    assert "Repository tests and linters were not run locally" in body
    assert "approved this prepared change" in body


def test_pr_description_rejects_generic_title_and_missing_file_mention():
    with pytest.raises(ValueError, match="generic"):
        validate_pr_description("Fix issue", "## Linked issue\nFixes #1", ["src/main.py"], 1)

    body = build_pr_description(
        repo="owner/repo", issue=1, issue_url="https://github.com/owner/repo/issues/1",
        issue_title="Correct parser output", issue_body="", title="parser: return expected tokens",
        summary="Adjust token generation.", paths=["src/parser.py"], model="test-model",
        human_approved=False, autonomous=True,
    )
    with pytest.raises(ValueError, match="every changed file"):
        validate_pr_description("parser: return expected tokens", body, ["src/other.py"], 1)
