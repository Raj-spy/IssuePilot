import asyncio

from issuepilot.config import Settings
from issuepilot.fixer import locate, solve
from issuepilot.schemas import FileSelection, SearchKeywords

ISSUE = "Source code for internal/stackql/tablenamespace is not available"
TARGET = "internal/stackql/tablenamespace/table.go"


class FixtureGitHub:
    def __init__(self, tree, *, search_matches=None):
        self.tree = tree
        self.search_matches = search_matches or []
        self.tree_requests = []
        self.search_requests = []

    async def get_commit(self, repo, ref):
        return {"tree": {"sha": "tree-sha"}}

    async def get_tree(self, repo, sha, *, recursive=False):
        self.tree_requests.append((repo, sha, recursive))
        return self.tree

    async def search_code(self, repo, keywords, per_page=10):
        self.search_requests.append((repo, keywords, per_page))
        return self.search_matches

    async def file_text(self, repo, path, ref=None):
        return None


class FixtureLLM:
    def __init__(self):
        self.schemas = []

    async def json(self, system, user, *, schema, **kwargs):
        self.schemas.append(schema)
        if schema is SearchKeywords:
            return {"keywords": ["tablenamespace"]}
        assert schema is FileSelection
        return {"files": [TARGET]}


def test_recursive_tree_finds_ranked_nested_package_and_filters_generated_files():
    github = FixtureGitHub({
        "truncated": False,
        "tree": [
            {"path": "internal/stackql/tablenamespace/table.go", "type": "blob"},
            {"path": "internal/other/table.go", "type": "blob"},
            {"path": "vendor/internal/stackql/tablenamespace/vendor.go", "type": "blob"},
            {"path": "internal/stackql/tablenamespace/table.pb.go", "type": "blob"},
            {"path": "go.sum", "type": "blob"},
            {"path": "assets/logo.png", "type": "blob"},
        ],
    })
    llm = FixtureLLM()

    selected = asyncio.run(locate(github, llm, "stackql/stackql", ISSUE, "commit-sha"))

    assert selected == [TARGET]
    assert github.tree_requests == [("stackql/stackql", "tree-sha", True)]
    assert github.search_requests == []
    assert llm.schemas == [FileSelection]


def test_truncated_recursive_tree_falls_back_to_code_search(caplog):
    github = FixtureGitHub(
        {"truncated": True, "tree": []},
        search_matches=[
            {"path": TARGET},
            {"path": "vendor/internal/stackql/tablenamespace/vendor.go"},
        ],
    )
    llm = FixtureLLM()

    selected = asyncio.run(locate(github, llm, "stackql/stackql", ISSUE, "commit-sha"))

    assert selected == [TARGET]
    assert github.search_requests == [("stackql/stackql", ["tablenamespace"], 10)]
    assert llm.schemas == [SearchKeywords, FileSelection]
    assert "truncated" in caplog.text


def test_empty_tree_abstains_without_a_file_selection_llm_call():
    github = FixtureGitHub({"truncated": False, "tree": []})
    llm = FixtureLLM()

    result = asyncio.run(solve(
        Settings(_env_file=None), github, llm, "stackql/stackql", "commit-sha",
        ISSUE, brief="fixture repository",
    ))

    assert not result.ok
    assert "could not locate relevant files" in result.reason
    assert llm.schemas == []
