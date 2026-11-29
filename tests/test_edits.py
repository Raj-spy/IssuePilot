import pytest

from issuepilot.edits import EditError, apply_changes, apply_edit, apply_remote_changes
from issuepilot.llm import parse_json
from issuepilot.repo import bans_ai


def test_exact():
    assert apply_edit("a\nb\nc\n", "b", "B") == "a\nB\nc\n"


def test_fuzzy_reindent():
    src = "def f():\n    x = 1\n    return x\n"
    out = apply_edit(src, "x = 1\nreturn x", "x = 2\nreturn x")
    assert out == "def f():\n    x = 2\n    return x\n"


def test_ambiguous_and_missing():
    with pytest.raises(EditError):
        apply_edit("a\na\n", "a", "b")
    with pytest.raises(EditError):
        apply_edit("a\n", "zzz", "b")


def test_path_escape(tmp_path):
    with pytest.raises(EditError):
        apply_changes(tmp_path, {"new_files": [{"path": "../evil.txt", "content": "x"}]})


def test_apply_changes(tmp_path):
    (tmp_path / "m.py").write_text("print('a')\n")
    ch = apply_changes(tmp_path, {"edits": [{"path": "m.py", "search": "'a'", "replace": "'b'"}],
                                  "new_files": [{"path": "t/new.py", "content": "x=1\n"}]})
    assert sorted(ch) == ["m.py", "t/new.py"] and (tmp_path / "m.py").read_text() == "print('b')\n"


def test_apply_remote_changes_and_reject_unfetched_or_unsafe_paths():
    original = {"src/calc.py": "def add(a, b):\n    return a - b\n"}
    changed = apply_remote_changes(original, {
        "edits": [{"path": "src/calc.py", "search": "return a - b", "replace": "return a + b"}],
        "new_files": [{"path": "tests/test_calc.py", "content": "assert True\n"}],
    })
    assert changed == {
        "src/calc.py": "def add(a, b):\n    return a + b\n",
        "tests/test_calc.py": "assert True\n",
    }
    with pytest.raises(EditError):
        apply_remote_changes(original, {"edits": [{"path": "../outside.py", "search": "x", "replace": "y"}]})
    with pytest.raises(EditError):
        apply_remote_changes(original, {"edits": [{"path": "not-fetched.py", "search": "x", "replace": "y"}]})


def test_parse_json_fenced():
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_ai_ban():
    assert bans_ai("We do not accept AI-generated pull requests.")
    assert not bans_ai("We welcome contributions of all kinds.")
