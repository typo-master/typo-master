"""Autopilot 闭环：搜索 → 评分 → 扫描修复 → 受控提 PR。全程 mock，不触网。"""

import json

import pytest

from src.web3_typo_hunter.core.contribution_orchestrator import ContributionOrchestrator
from src.web3_typo_hunter.core.repo_scorer import ContributionFriendliness


@pytest.fixture(autouse=True)
def _relax_pr_quality_for_unit_tests(monkeypatch):
    """单测用的小仓库只有 50 星、单文件；把质量阈值调到 1，专注测行为而非阈值。

    阈值本身在 test_pr_quality.py 里单独验证。
    """
    import src.web3_typo_hunter.core.pr_quality as quality

    monkeypatch.setattr(
        quality, "_load_pr_thresholds",
        lambda: {"min_typos_for_pr": 1, "min_stars_for_pr": 1},
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_saved_pr_history(tmp_path, monkeypatch):
    """单测的账本、说明和日志都离开项目目录，避免把夹具地址写进历史。"""
    import logging

    import src.web3_typo_hunter.core.pr_history as history

    monkeypatch.setattr(history, "LEDGER_PATH", tmp_path / "autopilot_pr_history.jsonl")
    monkeypatch.setattr(history, "DOC_PATH", tmp_path / "saved-pr-history.md")
    # 2027-01-01 起，往别人的仓库提 PR 默认被拒（见 contribution_scope）。这些用例
    # 测的是 autopilot 的行为而不是归属策略，所以显式把夹具里的 owner 加入白名单；
    # 归属策略本身在 test_contribution_scope.py 里单独验证。
    import src.web3_typo_hunter.core.contribution_scope as scope

    monkeypatch.setattr(scope, "allowed_external_repos",
                        lambda: ["acme", "sample", "other", "magic-wormhole",
                                 "kaosat-dev", "bot"])
    # 2027-01-02 起归属判据换成 GitHub 的真实 push 权限（见 contributable_repos）。
    # 这些用例测的是 autopilot 的行为而不是归属策略，所以关掉 push 权限查询，
    # 判定退回 opt-in 白名单（即上面的 owner 列表）；归属策略本身在
    # test_contributable_repos.py 里单独验证。关掉还有一个好处：单测不会真的去
    # 打 /user/repos（生产账号 3000+ 仓、几十页、上百秒）。
    import src.web3_typo_hunter.core.contributable_repos as contributable

    monkeypatch.setenv(contributable.ENV_DISABLE, "1")
    monkeypatch.delenv(contributable.ENV_WRITABLE_LIST, raising=False)
    contributable.reset_writable_cache()
    contributable.reset_push_cache()
    product_log = logging.getLogger("web3_typo_hunter")
    detached = [handler for handler in list(product_log.handlers) if isinstance(handler, logging.FileHandler)]
    for handler in detached:
        product_log.removeHandler(handler)
    sink = logging.FileHandler(tmp_path / "test-web3.log", encoding="utf-8")
    product_log.addHandler(sink)
    try:
        yield
    finally:
        product_log.removeHandler(sink)
        sink.close()
        for handler in detached:
            product_log.addHandler(handler)


def _repo(full_name, score):
    return {"full_name": full_name, "contribution_friendliness_score": score}


class _GitHub:
    def __init__(self, login="bot", open_prs=None):
        self.token = "test-token"
        self.login = login
        self.open_prs = open_prs or {}

    def get_authenticated_user(self):
        return self.login

    def get_pull_requests(self, owner, repo, state="open", per_page=30):
        if state == "closed":
            return getattr(self, "closed_prs", {}).get(f"{owner}/{repo}", [])
        return self.open_prs.get(f"{owner}/{repo}", [])


def _orch(monkeypatch, github, outcomes):
    orch = ContributionOrchestrator(github_client=github)
    calls = []
    calls_search = []

    def fake_search(self, days=None, min_stars=None, limit=None, topics=None, query=None, languages=None):
        calls_search.append({"topics": topics, "query": query, "languages": languages})
        return [{"full_name": name} for name in outcomes]

    def fake_find(repos, top_n=10):
        ranked = [_repo(name, outcomes[name]["score"]) for name in outcomes]
        ranked.sort(key=lambda r: r["contribution_friendliness_score"], reverse=True)
        return ranked[:top_n]

    def fake_contribute(owner, repo, create_pr=True, branch_name=None):
        calls.append((owner, repo, create_pr))
        spec = outcomes[f"{owner}/{repo}"]
        return {
            "success": True,
            "pr_created": bool(create_pr and spec.get("pr")),
            "typos_found": spec.get("typos", 1),
            "pr_url": "https://github.com/example/pr/1" if create_pr and spec.get("pr") else None,
        }

    def fake_known(*, create_pr=True, limit=5, min_stars=50, llm_client=None):
        calls.append(("known", "typos", create_pr, min_stars))
        return {
            "success": True,
            "pr_created": bool(create_pr),
            "repo": "acme/docs",
            "path": "README.md",
            "typo": "recieve",
            "pr_url": "https://github.com/example/pr/1" if create_pr else None,
        }

    monkeypatch.setattr(
        "src.web3_typo_hunter.discovery.repo_finder.RepoFinder.search_repos",
        fake_search,
    )
    monkeypatch.setattr(orch, "find_opportunities", fake_find)
    monkeypatch.setattr(orch, "contribute_typo_pr", fake_contribute)
    monkeypatch.setattr(orch, "contribute_known_typos", fake_known)
    return orch, calls, calls_search


@pytest.mark.unit
def test_autopilot_defaults_to_dry_run(monkeypatch):
    outcomes = {
        "acme/one": {"score": 80, "pr": True},
        "acme/two": {"score": 40, "pr": True},
    }
    orch, calls, _searches = _orch(monkeypatch, _GitHub(), outcomes)

    result = orch.run_autopilot(search_limit=5, max_prs=3, kinds=["typo"], create_pr=False)

    assert result["dry_run"] is True
    assert result["prs_created"] == 0
    assert calls == [("known", "typos", False, 50)]
    assert result["attempts"][0]["pr_created"] is False


@pytest.mark.unit
def test_autopilot_respects_max_prs_and_score(monkeypatch):
    outcomes = {
        "acme/high": {"score": 90, "pr": True},
        "acme/mid": {"score": 70, "pr": True},
        "acme/low": {"score": 10, "pr": True},
    }
    orch, calls, _searches = _orch(monkeypatch, _GitHub(), outcomes)

    result = orch.run_autopilot(create_pr=True, max_prs=1, min_score=50, search_limit=5, kinds=["typo"])

    assert result["dry_run"] is False
    assert result["prs_created"] == 1
    # typo 是全局搜索，不按仓库评分，所以没有 eligible。
    assert result["eligible"] == 0
    assert calls == [("known", "typos", True, 50)]
    assert result["attempts"][0]["pr_url"].startswith("https://")

    scored = orch.run_autopilot(create_pr=False, max_prs=1, min_score=50, search_limit=5, kinds=["translation"])
    assert scored["eligible"] == 2


@pytest.mark.unit
def test_autopilot_skips_repos_with_existing_pr(monkeypatch):
    outcomes = {
        "acme/taken": {"score": 95, "pr": True},
        "acme/fresh": {"score": 80, "pr": True},
    }
    github = _GitHub(open_prs={"acme/taken": [{"user": {"login": "bot"}}]})
    orch, calls, _searches = _orch(monkeypatch, github, outcomes)

    result = orch.run_autopilot(create_pr=True, max_prs=2, search_limit=5, kinds=["translation"])

    assert calls == []
    skipped = [a for a in result["attempts"] if a.get("skipped")]
    assert skipped[0]["repo"] == "acme/taken"
    assert result["prs_created"] == 0


@pytest.mark.unit
def test_already_has_open_pr_matches_login_case_insensitively():
    orch = ContributionOrchestrator(
        github_client=_GitHub(login="Bot", open_prs={"acme/r": [{"user": {"login": "bot"}}]})
    )
    assert orch._already_has_open_pr("acme", "r") is True
    assert orch._already_has_open_pr("acme", "missing") is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_runtime_routes_autopilot_skill():
    """web3_autopilot 必须在技能白名单里，否则 execute_skill 到不了实现。"""
    import ast
    from pathlib import Path

    source = Path("app/agent/runtime.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    allowlist = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "web3_skills":
                    allowlist = ast.literal_eval(node.value)
    assert allowlist is not None
    assert "web3_autopilot" in allowlist

    dispatch = None
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "normalized_name"
            and any(isinstance(c, ast.Name) and c.id == "web3_skills" for c in node.test.comparators)
        ):
            dispatch = ast.get_source_segment(source, node)
    assert dispatch is not None
    assert "_execute_web3_skill" in dispatch


@pytest.mark.unit
def test_prepare_does_not_fork_until_push(tmp_path):
    """干跑克隆上游即可，create_fork 只能出现在 push。"""
    from git import Repo

    from src.web3_typo_hunter.core.github_client import ForkResult
    from src.web3_typo_hunter.core.repo_workspace import RepoWorkspaceManager

    upstream = tmp_path / "upstream"
    Repo.init(upstream).index.commit("init", author_date="0 +0000", committer_date="0 +0000") if False else None
    repo = Repo.init(upstream)
    readme = upstream / "README.md"
    readme.write_text("hello\n", encoding="utf-8")
    repo.index.add(["README.md"])
    repo.index.commit("init")
    repo.git.checkout("-b", "main")
    repo.git.branch("-D", "master")

    class GitHub:
        token = "secret-token"

        def get_repository(self, owner, name):
            return {"clone_url": str(upstream), "permissions": {"push": False}, "default_branch": "main"}

        def create_fork(self, owner, name):
            raise AssertionError("prepare/dry-run must not fork")

    manager = RepoWorkspaceManager(github_client=GitHub(), base_path=str(tmp_path / "work"))
    ws = manager.prepare("acme", "demo", branch_name="fix/typos-1")

    assert (tmp_path / "work" / "acme__demo" / "README.md").exists()
    assert ws.fork_full_name is None
    assert ws.fork_owner == ""

    forked = {}

    def create_fork(owner, name):
        forked["called"] = True
        return ForkResult(
            success=True,
            fork_owner="bot",
            fork_full_name="bot/demo",
            fork_clone_url="https://github.com/bot/demo.git",
        )

    GitHub.create_fork = staticmethod(create_fork)
    assert manager.ensure_fork(ws) is True
    assert forked["called"] is True
    assert ws.fork_owner == "bot"
    origin_url = Repo(ws.local_path).remote("origin").url
    assert origin_url.startswith("https://x-access-token:secret-token@github.com/bot/demo.git")
    assert "secret-token" not in repr(ws)
    assert manager._redact(f"push {origin_url} failed") == (
        "push https://x-access-token:***@github.com/bot/demo.git failed"
    )


@pytest.mark.unit
def test_autopilot_covers_issues_and_unrestricted_search(monkeypatch):
    outcomes = {"acme/one": {"score": 80, "pr": True}}
    orch, calls, searches = _orch(monkeypatch, _GitHub(), outcomes)
    issue_calls = []

    def fake_review(*, create_pr=False, limit=5, llm_client=None):
        issue_calls.append(("review", create_pr))
        return {"success": True, "pr_created": False, "issue_number": 7, "repo": "acme/one", "reason": "dry run"}

    monkeypatch.setattr(orch, "review_bug_issues", fake_review)
    result = orch.run_autopilot(search_limit=3, kinds=["typo", "issue"], create_pr=False)

    # typo 和 bug 审查都是全局搜索，不打仓库搜索，也不做逐仓评分。
    assert searches == []
    assert result["kinds"] == ["typo", "issue"]
    assert ("known", "typos", False, 50) in calls
    # 全局搜索，候选仓库再多也只审查一次，并且排在 typo 前面。
    assert issue_calls == [("review", False)]
    assert [item["kind"] for item in result["attempts"]] == ["issue", "typo"]
    assert result["attempted"] == 2

    capped_calls = []

    def fake_review_opens(*, create_pr=False, limit=5, llm_client=None):
        capped_calls.append("issue")
        return {"success": True, "pr_created": True, "repo": "acme/one", "pr_url": "https://github.com/acme/one/pull/2"}

    monkeypatch.setattr(orch, "review_bug_issues", fake_review_opens)
    monkeypatch.setattr(
        orch,
        "contribute_known_typos",
        lambda **kwargs: capped_calls.append("typo") or {"pr_created": True},
    )
    capped = orch.run_autopilot(search_limit=3, kinds=["typo", "issue"], create_pr=True, max_prs=1)
    assert capped_calls == ["issue"]
    assert capped["prs_created"] == 1

    orch.run_autopilot(search_limit=3, kinds=["translation"], create_pr=False)
    assert searches[-1]["topics"] is None
    assert searches[-1]["query"] is None


@pytest.mark.unit
def test_known_typo_submits_only_the_matched_file(monkeypatch):
    """同仓多个 typo 聚合成一个 PR（单 typo 会被质量闸门拒绝）。"""
    class GitHub(_GitHub):
        def search_code(self, query, per_page=10):
            # recieve 的首轮搜索命中 API.md；后续按仓库补找也指向同一文件。
            return {"items": [{
                "path": "API.md",
                "repository": {"full_name": "acme/docs", "fork": False, "stargazers_count": 50},
            }]}

        def get_file_content(self, owner, repo, path):
            return "Please recieve this update. seperate occured definately untill\n"

    github = GitHub()
    github.get_file = lambda owner, repo, path: {"text": "Please recieve this update.\n", "sha": "abc"}
    # submit_multiple_fixes 会读 before 内容比对，确保与本题一致
    github.create_fork = lambda owner, repo: __import__(
        "src.web3_typo_hunter.core.github_client", fromlist=["ForkResult"]
    ).ForkResult(success=True, fork_owner="bot", fork_full_name="bot/docs")
    github._get_default_branch = lambda owner, repo: "main"
    github.get_branch_sha = lambda owner, repo, branch: "sha-1"
    github.create_branch = lambda owner, repo, branch, from_sha: True
    written = {}

    def put_file(owner, repo, path, content, message, sha, branch):
        written["content"] = content
        written["path"] = path
        return {"success": True}

    github.put_file = put_file
    github.create_pull_request = lambda **kwargs: {"success": True, "html_url": "https://github.com/acme/docs/pull/9", "number": 9}
    orch = ContributionOrchestrator(github_client=github)

    result = orch.contribute_known_typos(create_pr=True, limit=3, min_stars=0)

    assert result["pr_created"] is True
    assert result["pr_url"].endswith("/pull/9")
    assert written["path"] == "API.md"
    # 同一文件的 4 处 typo 都被替换
    assert "recieve" not in written["content"]
    assert "receive" in written["content"]
    assert "separate" in written["content"] and "occurred" in written["content"]


@pytest.mark.unit
def test_known_typo_uses_llm_generated_pr_text():
    class GitHub(_SearchGitHub):
        def get_readme(self, owner, repo):
            return "A small widget library for building dashboards."

    github = GitHub([{
        "path": "API.md",
        "repository": {"full_name": "acme/docs", "fork": False, "stargazers_count": 50},
    }])
    github.create_fork = lambda owner, repo: __import__(
        "src.web3_typo_hunter.core.github_client", fromlist=["ForkResult"]
    ).ForkResult(success=True, fork_owner="bot", fork_full_name="bot/docs")
    github.get_branch_sha = lambda owner, repo, branch: "sha-1"
    github.create_branch = lambda owner, repo, branch, from_sha: True
    github.put_file = lambda owner, repo, path, content, message, sha, branch: {"success": True}
    captured = {}

    def create_pull_request(**kwargs):
        captured.update(kwargs)
        return {"success": True, "html_url": "https://github.com/acme/docs/pull/9", "number": 9}

    github.create_pull_request = create_pull_request

    class LLM:
        is_enabled = True

        def generate_text(self, **kwargs):
            return {
                "success": True,
                "text": '{"title": "Fix receive typo in API.md", '
                        '"body": "## Summary\\n\\nCorrects `recieve` to `receive`."}',
            }

    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=True, limit=3, llm_client=LLM()
    )

    assert result["pr_created"] is True
    assert captured["title"] == "Fix receive typo in API.md"
    assert "receive" in captured["body"]
    assert result["pr_language"] == "en"
    assert result["pr_content_source"] == "llm"


@pytest.mark.unit
def test_bug_review_fixes_only_explicit_broken_link(monkeypatch):
    body = (
        "README links to ./AGENTS.md. The repo has agents.md (lowercase). "
        "https://github.com/acme/app/blob/main/AGENTS.md returns 404."
    )

    class GitHub(_GitHub):
        def search_issues(self, query, sort="updated", order="desc", per_page=30, page=1):
            if page > 1:
                return {"items": []}
            return {"items": [{
                "number": 280,
                "repository_url": "https://api.github.com/repos/acme/app",
                "body": body,
            }]}

        def get_file_content(self, owner, repo, path):
            assert path == "README.md"
            return "See [`AGENTS.md`](./AGENTS.md) first.\n"

    github = GitHub()
    github.get_file = lambda owner, repo, path: {"text": "See [`AGENTS.md`](./AGENTS.md) first.\n", "sha": "abc"}
    github.create_fork = lambda owner, repo: __import__(
        "src.web3_typo_hunter.core.github_client", fromlist=["ForkResult"]
    ).ForkResult(success=True, fork_owner="bot", fork_full_name="bot/app")
    github._get_default_branch = lambda owner, repo: "main"
    github.get_branch_sha = lambda owner, repo, branch: "sha-1"
    github.create_branch = lambda owner, repo, branch, from_sha: True
    written = {}
    github.put_file = lambda owner, repo, path, content, message, sha, branch: written.update(path=path, content=content) or {"success": True}
    github.create_pull_request = lambda **kwargs: {"success": True, "html_url": "https://github.com/acme/app/pull/3", "number": 3}
    orch = ContributionOrchestrator(github_client=github)

    result = orch.review_bug_issues(create_pr=True, limit=3)

    assert result["pr_created"] is True
    assert result["issue_number"] == 280
    assert written["content"] == "See [`AGENTS.md`](./agents.md) first.\n"


@pytest.mark.unit
def test_bug_review_skips_issue_without_explicit_fix():
    class GitHub(_GitHub):
        def search_issues(self, query, sort="updated", order="desc", per_page=30, page=1):
            if page > 1:
                return {"items": []}
            return {"items": [{
                "number": 9,
                "repository_url": "https://api.github.com/repos/acme/app",
                "body": "The app crashes sometimes. Please investigate.",
            }]}

    orch = ContributionOrchestrator(github_client=GitHub())
    result = orch.review_bug_issues(create_pr=True, limit=3)

    assert result["pr_created"] is False
    assert result["examined"][0]["reason"] == "no explicit fix"


@pytest.mark.unit
def test_attempt_issue_dry_run_does_not_execute(monkeypatch):
    github = _GitHub()
    github.get_issues = lambda owner, repo, state="open", labels=None, per_page=5: [
        {"number": 9, "title": "Docs typo in README"}
    ]
    orch = ContributionOrchestrator(github_client=github)

    def fail_execute(*args, **kwargs):
        raise AssertionError("dry run must not execute a fix")

    monkeypatch.setattr(
        "src.web3_typo_hunter.core.goal_executor.GoalWorkItemExecutor.execute",
        fail_execute,
    )
    result = orch._attempt_issue("acme", "demo", create_pr=False)

    assert result["pr_created"] is False
    assert result["issue_number"] == 9
    assert result["reason"] == "dry run"


@pytest.mark.unit
def test_loop_stops_after_max_runs(monkeypatch, tmp_path):
    import src.web3_typo_hunter.core.autopilot_loop as loop

    seen = []

    class Orch:
        def __init__(self, github_client=None):
            pass

        def run_autopilot(self, **kwargs):
            seen.append(kwargs["kinds"])
            return {"success": True, "dry_run": True, "attempts": [], "prs_created": 0,
                    "candidates": 0, "attempted": 0, "kinds": kwargs["kinds"]}

    monkeypatch.setattr(loop, "ContributionOrchestrator", Orch)
    monkeypatch.setattr(loop, "GitHubClient", lambda token: object())
    monkeypatch.setattr(loop, "_load_llm", lambda: None)
    monkeypatch.setattr(loop, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(loop, "_STOP", False)

    args = loop.build_parser().parse_args([
        "--token", "t", "--max-runs", "2", "--interval", "0", "--kinds", "typo,issue",
    ])
    loop.run_forever(args)

    assert seen == [["typo", "issue"], ["typo", "issue"]]
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["run"] == 2
    assert state["result"]["dry_run"] is True


@pytest.mark.unit
def test_already_has_open_pr_fails_open_when_user_lookup_breaks():
    class Broken(_GitHub):
        def get_authenticated_user(self):
            raise RuntimeError("no network")

    orch = ContributionOrchestrator(github_client=Broken())
    assert orch._already_has_open_pr("acme", "r") is False


def _writes():
    calls = {"fork": 0, "branch": 0, "put": 0, "pr": 0}

    def create_fork(owner, repo):
        calls["fork"] += 1
        from src.web3_typo_hunter.core.github_client import ForkResult
        return ForkResult(success=True, fork_owner="bot", fork_full_name=f"bot/{repo}")

    def create_branch(owner, repo, branch, from_sha):
        calls["branch"] += 1
        return True

    def put_file(owner, repo, path, content, message, sha, branch):
        calls["put"] += 1
        calls["path"] = path
        calls["content"] = content
        return {"success": True}

    def create_pull_request(**kwargs):
        calls["pr"] += 1
        return {"success": True, "html_url": "https://github.com/acme/docs/pull/9", "number": 9}

    return calls, create_fork, create_branch, put_file, create_pull_request


class _SearchGitHub(_GitHub):
    def __init__(self, items, repos=None, file_text="Please recieve this update.\n"):
        super().__init__()
        self.items = items
        self.repos = repos or {}
        self.file_text = file_text
        self.fetched = []

    def search_code(self, query, per_page=10):
        if "recieve" not in query:
            return {"items": []}
        return {"items": self.items}

    def get_repository(self, owner, repo):
        return self.repos.get(f"{owner}/{repo}")

    def get_file_content(self, owner, repo, path):
        self.fetched.append(f"{owner}/{repo}:{path}")
        return self.file_text

    def get_file(self, owner, repo, path):
        return {"text": self.file_text, "sha": "abc"}

    def _get_default_branch(self, owner, repo):
        return "main"

    def get_branch_sha(self, owner, repo, branch):
        return "sha-1"


@pytest.mark.unit
def test_known_typo_returns_hit_at_min_stars_without_writes():
    github = _SearchGitHub([
        {"path": "LOW.md", "repository": {"full_name": "acme/low", "fork": False, "stargazers_count": 49}},
        {"path": "OK.md", "repository": {"full_name": "acme/ok", "fork": False, "stargazers_count": 50}},
    ])
    calls, create_fork, create_branch, put_file, create_pull_request = _writes()
    github.create_fork = create_fork
    github.create_branch = create_branch
    github.put_file = put_file
    github.create_pull_request = create_pull_request
    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=False, limit=5, min_stars=50
    )

    assert result["success"] is True
    assert result["repo"] == "acme/ok"
    assert result["path"] == "OK.md"
    assert result["typo"] == "recieve"
    assert result["stars"] == 50
    assert github.fetched == ["acme/ok:OK.md"]
    assert calls["fork"] == calls["branch"] == calls["put"] == calls["pr"] == 0


@pytest.mark.unit
def test_known_typo_below_min_stars_is_not_a_target():
    github = _SearchGitHub([
        {"path": "LOW.md", "repository": {"full_name": "acme/low", "fork": False, "stargazers_count": 49}},
    ])
    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=False, limit=2, min_stars=50
    )

    assert result["success"] is True
    assert result["pr_created"] is False
    assert result["reason"] == "no in-threshold typo"
    assert result.get("repo") is None
    assert github.fetched == []


@pytest.mark.unit
def test_known_typo_loads_missing_star_count_before_accepting():
    github = _SearchGitHub(
        [{"path": "API.md", "repository": {"full_name": "acme/docs", "fork": False}}],
        repos={"acme/docs": {"stargazers_count": 80}},
    )
    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=False, limit=2, min_stars=50
    )

    assert result["repo"] == "acme/docs"
    assert result["path"] == "API.md"
    assert result["typo"] == "recieve"
    assert result["stars"] == 80


@pytest.mark.unit
def test_known_typo_unknown_stars_are_not_a_target():
    github = _SearchGitHub(
        [{"path": "API.md", "repository": {"full_name": "acme/docs", "fork": False}}],
        repos={"acme/docs": {"message": "Not Found", "status_code": 404}},
    )
    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=False, limit=1, min_stars=50
    )

    assert result["reason"] == "no in-threshold typo"
    assert result.get("repo") is None


@pytest.mark.unit
def test_code_search_auth_permission_and_rate_limit_fail_the_run():
    cases = (
        ({"message": "Requires authentication", "status_code": 401}, "authentication"),
        ({"message": "Resource not accessible by integration", "status_code": 403}, "permission"),
        ({"message": "API rate limit exceeded for this account", "status_code": 403}, "rate limit"),
    )
    for payload, reason in cases:
        class GitHub(_GitHub):
            def search_code(self, query, per_page=10):
                return payload

        result = ContributionOrchestrator(github_client=GitHub()).run_autopilot(
            kinds=["typo"], create_pr=False, search_limit=2, min_stars=50
        )
        assert result["success"] is False
        assert result["dry_run"] is True
        assert result["prs_created"] == 0
        assert result["attempts"][0]["reason"] == reason
        assert "no in-threshold typo" not in result["attempts"][0]["reason"]
        assert "no confirmed typo" not in json.dumps(result)


@pytest.mark.unit
def test_star_lookup_auth_failure_is_not_an_empty_result():
    github = _SearchGitHub(
        [{"path": "API.md", "repository": {"full_name": "acme/docs", "fork": False}}],
        repos={"acme/docs": {"message": "Requires authentication", "status_code": 401}},
    )
    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=False, limit=1, min_stars=50
    )

    assert result["success"] is False
    assert result["reason"] == "authentication"
    assert result.get("repo") is None


@pytest.mark.unit
def test_gate_stats_count_passed_and_blocked(monkeypatch):
    """汇报必须区分「挡掉了垃圾」和「没找到东西」：run_autopilot 带出 gates。"""
    import src.web3_typo_hunter.core.contribution_orchestrator as orch_mod

    class Verdict:
        def __init__(self, ok, code="", metrics=None):
            self.ok = ok
            self.code = code
            self.reasons = [] if ok else ["synthetic rejection"]
            self.metrics = metrics or {}

    orch = ContributionOrchestrator(github_client=_GitHub())

    def blocked(*, kind=None, repo=None, **kwargs):
        return Verdict(False, code="too_small")

    def passed(*, kind=None, repo=None, **kwargs):
        return Verdict(True, metrics={"changed_lines": 4})

    monkeypatch.setattr(orch_mod, "check_candidate", blocked)
    orch._record_gate(blocked())
    monkeypatch.setattr(orch_mod, "check_candidate", passed)
    orch._record_gate(passed(), changed_lines=4)

    assert orch._gate_stats["passed"] == 1
    assert orch._gate_stats["blocked"] == 1
    assert orch._gate_stats["codes"] == {"too_small": 1}
    assert orch._gate_stats["changed_lines"] == 4


@pytest.mark.unit
def test_run_autopilot_resets_gate_stats_each_round(monkeypatch):
    """上一轮的被挡数不能累计进这一轮。"""
    import src.web3_typo_hunter.core.contribution_orchestrator as orch_mod

    orch = ContributionOrchestrator(github_client=_GitHub())
    orch._gate_stats = {"passed": 7, "blocked": 9, "codes": {"too_small": 9}, "changed_lines": 11}

    def fake_known(*, create_pr=True, limit=5, min_stars=50, llm_client=None):
        return {"success": True, "pr_created": False, "reason": "no in-threshold typo"}

    monkeypatch.setattr(orch, "contribute_known_typos", fake_known)
    monkeypatch.setattr(orch_mod, "refresh_pr_states", lambda github: {"checked": 0, "updated": 0})

    result = orch.run_autopilot(kinds=["typo"], create_pr=False, search_limit=2, min_stars=50)

    assert result["gates"] == {"passed": 0, "blocked": 0, "codes": {}, "changed_lines": 0}


@pytest.mark.unit
def test_autopilot_round_log_reports_gates(caplog):
    """日志行要带候选/过闸/被挡/PR，否则 pm2 logs 里看不出这轮发生了什么。"""
    import logging

    import src.web3_typo_hunter.core.autopilot_loop as loop

    line = loop._gate_line({
        "candidates": 3, "prs_created": 1,
        "gates": {"passed": 2, "blocked": 4, "codes": {"too_small": 3, "foreign_repo": 1}},
    })
    assert "候选 3" in line
    assert "过闸 2" in line
    assert "被挡 4" in line
    assert "too_small=3" in line and "foreign_repo=1" in line
    assert "PR 1" in line
    assert loop._gate_line({}) == "候选 0 / 过闸 0 / 被挡 0 / PR 0"


@pytest.mark.unit
def test_shrink_carries_gate_stats(tmp_path):
    """状态文件是运维唯一视图，gates 必须写进去。"""
    import src.web3_typo_hunter.core.autopilot_loop as loop

    shrunk = loop._shrink({
        "success": True, "prs_created": 0, "candidates": 2, "attempted": 2,
        "gates": {"passed": 0, "blocked": 2, "codes": {"foreign_repo": 2}, "changed_lines": 0},
        "attempts": [],
    })
    assert shrunk["gates"]["blocked"] == 2
    assert shrunk["gates"]["codes"] == {"foreign_repo": 2}


@pytest.mark.unit
def test_cli_metrics_prints_report(monkeypatch):
    import asyncio

    import src.web3_typo_hunter.core.value_metrics as metrics
    from src.scripts.web3_typo_hunter_cli import run_metrics_command

    monkeypatch.setattr(
        metrics, "summarize",
        lambda days=None: {"window_days": days, "prs": 2, "terminal": 2, "merged": 1,
                           "rejected": 1, "blocked": 0, "pending": 0, "merge_rate": 0.5,
                           "maintainer_negative_rate": None, "commented_rejections": 0,
                           "silent_rejections": 1, "silent_rejection_rate": 0.5,
                           "blocked_rate": 0.0, "duplicate_submissions": 0,
                           "avg_files_changed": 1.0, "by_kind": {}, "by_month": {}},
    )

    class Args:
        days = 90
        json = False

    result = asyncio.run(run_metrics_command(Args()))
    assert result["merge_rate"] == 0.5
    assert result["window_days"] == 90


@pytest.mark.unit
def test_create_pr_on_submits_one_file_and_stops_at_max_prs():
    # 排序已按 rank_score（含星标与仓级战绩）来；这里给 acme/a 更高的星标，
    # 让本用例继续覆盖「一个仓一个 PR、达上限即停」，而不是碰巧依赖旧的排序键。
    github = _SearchGitHub([
        {"path": "A.md", "repository": {"full_name": "acme/a", "fork": False, "stargazers_count": 90}},
        {"path": "B.md", "repository": {"full_name": "acme/b", "fork": False, "stargazers_count": 80}},
    ])
    calls, create_fork, create_branch, put_file, create_pull_request = _writes()
    github.create_fork = create_fork
    github.create_branch = create_branch
    github.put_file = put_file
    github.create_pull_request = create_pull_request
    orch = ContributionOrchestrator(github_client=github)
    submitted = orch.contribute_known_typos(create_pr=True, limit=5, min_stars=50)

    assert submitted["pr_created"] is True
    assert submitted["repo"] == "acme/a"
    assert submitted["path"] == "A.md"
    assert calls == {"fork": 1, "branch": 1, "put": 1, "pr": 1, "path": "A.md", "content": "Please receive this update.\n"}

    searches = []
    github.search_code = lambda query, per_page=10: searches.append(query) or {"items": []}
    monkey_review = {"called": 0}

    def review(*, create_pr=False, limit=5, llm_client=None):
        monkey_review["called"] += 1
        return {"success": True, "pr_created": True, "repo": "acme/one", "pr_url": "https://github.com/acme/one/pull/2"}

    orch.review_bug_issues = review
    capped = orch.run_autopilot(kinds=["issue", "typo"], create_pr=True, max_prs=1, search_limit=2)
    assert capped["prs_created"] == 1
    assert searches == []
    assert monkey_review["called"] == 1

    idle = []
    github.search_code = lambda query, per_page=10: idle.append(query) or {"items": []}
    skipped = orch.run_autopilot(kinds=["typo"], create_pr=True, max_prs=0, search_limit=2)
    assert skipped["prs_created"] == 0
    assert idle == []


@pytest.mark.unit
def test_resolve_github_token_order(monkeypatch):
    from src.web3_typo_hunter.core.github_client import resolve_github_token

    calls = []
    monkeypatch.setattr(
        "src.web3_typo_hunter.core.github_client._read_gh_auth_token",
        lambda: calls.append("gh") or "from-gh",
    )
    monkeypatch.setenv("GITHUB_TOKEN", "from-env")
    assert resolve_github_token("from-cli") == "from-cli"
    assert calls == []
    assert resolve_github_token("  ") == "from-env"
    assert calls == []
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert resolve_github_token(None) == "from-gh"
    assert calls == ["gh"]
    monkeypatch.setattr("src.web3_typo_hunter.core.github_client._read_gh_auth_token", lambda: "")
    assert resolve_github_token(None) == ""


@pytest.mark.unit
def test_create_pr_switch_defaults():
    import sys

    from src.scripts.web3_typo_hunter_cli import parse_args
    from src.web3_typo_hunter.core.autopilot_loop import build_parser

    old = sys.argv
    try:
        sys.argv = ["web3_typo_hunter_cli.py", "autopilot"]
        cli_args = parse_args()
    finally:
        sys.argv = old
    assert cli_args.create_pr is True
    assert build_parser().parse_args([]).create_pr is True
    sys.argv = ["web3_typo_hunter_cli.py", "autopilot", "--no-create-pr"]
    try:
        closed = parse_args()
    finally:
        sys.argv = old
    assert closed.create_pr is False
    assert build_parser().parse_args(["--no-create-pr"]).create_pr is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cli_missing_token_exits_without_github(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr("src.web3_typo_hunter.core.github_client._read_gh_auth_token", lambda: "")

    def forbid(*args, **kwargs):
        raise AssertionError("missing token must not construct a GitHub client")

    monkeypatch.setattr("src.web3_typo_hunter.core.GitHubClient", forbid)
    from src.scripts.web3_typo_hunter_cli import run_autopilot_command

    class Args:
        token = None
        interval = 0

    with pytest.raises(SystemExit) as raised:
        await run_autopilot_command(Args())
    assert raised.value.code == 1


class _DefaultCreateGitHub(_SearchGitHub):
    """假 GitHub 边界。搜索和提交都走已交付的 autopilot，不替换被测方法。"""

    def __init__(self, token=None):
        super().__init__([
            {
                "path": "README.md",
                "repository": {"full_name": "acme/docs", "fork": False, "stargazers_count": 80},
            }
        ])
        self.token = token
        calls, create_fork, create_branch, put_file, create_pull_request = _writes()
        self.calls = calls
        self.create_fork = create_fork
        self.create_branch = create_branch
        self.put_file = put_file
        self.create_pull_request = create_pull_request

    def search_issues(self, query, sort="updated", order="desc", per_page=30, page=1):
        return {"items": []}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cli_and_skill_default_create_one_pr(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr("src.web3_typo_hunter.core.github_client._read_gh_auth_token", lambda: "from-gh")
    clients = []

    class Recording(_DefaultCreateGitHub):
        def __init__(self, token=None):
            super().__init__(token=token)
            clients.append(self)

    monkeypatch.setattr("src.web3_typo_hunter.core.GitHubClient", Recording)

    import sys

    from src.scripts.web3_typo_hunter_cli import parse_args, run_autopilot_command

    old = sys.argv
    try:
        sys.argv = ["web3_typo_hunter_cli.py", "autopilot"]
        args = parse_args()
    finally:
        sys.argv = old
    assert args.create_pr is True
    result = await run_autopilot_command(args)
    typo = next(item for item in result["attempts"] if item["kind"] == "typo")
    assert result["success"] is True
    assert result["dry_run"] is False
    assert result["prs_created"] == 1
    assert typo["repo"] == "acme/docs"
    assert typo["path"] == "README.md"
    assert typo["typo"] == "recieve"
    assert typo["stars"] >= 50
    assert typo["pr_url"] == "https://github.com/acme/docs/pull/9"
    assert clients[0].token == "from-gh"
    assert clients[0].calls["fork"] == clients[0].calls["branch"] == clients[0].calls["put"] == clients[0].calls["pr"] == 1

    import importlib

    sys.modules.pop("app.agent.runtime", None)
    runtime_mod = importlib.import_module("app.agent.runtime")
    runtime = object.__new__(runtime_mod.TypeAgentRuntime)
    skill = await runtime._execute_web3_skill("web3_autopilot", {})
    skill_typo = next(item for item in skill["result"]["attempts"] if item["kind"] == "typo")
    assert skill["success"] is True
    assert skill["result"]["dry_run"] is False
    assert skill["result"]["prs_created"] == 1
    assert skill_typo["stars"] >= 50
    assert clients[1].token == "from-gh"
    assert clients[1].calls["pr"] == 1

    try:
        sys.argv = ["web3_typo_hunter_cli.py", "autopilot", "--no-create-pr"]
        closed_args = parse_args()
    finally:
        sys.argv = old
    assert closed_args.create_pr is False
    closed = await run_autopilot_command(closed_args)
    closed_typo = next(item for item in closed["attempts"] if item["kind"] == "typo")
    assert closed["success"] is True
    assert closed["dry_run"] is True
    assert closed["prs_created"] == 0
    assert closed_typo["reason"] == "dry run"
    assert closed_typo["repo"] == "acme/docs"
    assert clients[2].calls["fork"] == clients[2].calls["branch"] == clients[2].calls["put"] == clients[2].calls["pr"] == 0

    skill_off = await runtime._execute_web3_skill("web3_autopilot", {"create_pr": False})
    assert skill_off["result"]["dry_run"] is True
    assert skill_off["result"]["prs_created"] == 0
    assert clients[3].calls["fork"] == clients[3].calls["branch"] == clients[3].calls["put"] == clients[3].calls["pr"] == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cli_interval_runs_forever_on_main_thread(monkeypatch, tmp_path):
    """interval>0 必须在主线程进入常驻循环，否则 signal.signal 会在第一轮前抛 ValueError。"""
    import threading

    import src.web3_typo_hunter.core.autopilot_loop as loop

    seen = {}

    class Orch:
        def __init__(self, github_client=None):
            seen["token"] = getattr(github_client, "token", None)

        def run_autopilot(self, **kwargs):
            seen["main"] = threading.current_thread() is threading.main_thread()
            seen["create_pr"] = kwargs["create_pr"]
            return {
                "success": True,
                "dry_run": not kwargs["create_pr"],
                "attempts": [],
                "prs_created": 0,
                "candidates": 0,
                "attempted": 0,
                "kinds": kwargs["kinds"],
            }

    monkeypatch.setattr(loop, "ContributionOrchestrator", Orch)
    monkeypatch.setattr(loop, "GitHubClient", lambda token: type("Client", (), {"token": token})())
    monkeypatch.setattr(loop, "_load_llm", lambda: None)
    monkeypatch.setattr(loop, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(loop, "_STOP", False)

    from src.scripts.web3_typo_hunter_cli import run_autopilot_command

    class Args:
        token = "from-cli"
        interval = 1
        max_runs = 1
        kinds = "typo"
        languages = "Python"
        days = 30
        min_stars = 50
        search_limit = 1
        max_prs = 1
        min_score = 0.0
        query = ""
        create_pr = False

    result = await run_autopilot_command(Args())

    assert result == {"success": True, "loop": True}
    assert seen["main"] is True
    assert seen["create_pr"] is False
    assert seen["token"] == "from-cli"
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["run"] == 1
    assert state["result"]["dry_run"] is True


@pytest.mark.unit
def test_run_forever_off_main_thread_still_completes_a_pass(monkeypatch, tmp_path):
    import threading

    import src.web3_typo_hunter.core.autopilot_loop as loop

    seen = {}

    class Orch:
        def __init__(self, github_client=None):
            pass

        def run_autopilot(self, **kwargs):
            seen["ran"] = True
            seen["main"] = threading.current_thread() is threading.main_thread()
            return {
                "success": True,
                "dry_run": True,
                "attempts": [],
                "prs_created": 0,
                "candidates": 0,
                "attempted": 0,
                "kinds": kwargs["kinds"],
            }

    monkeypatch.setattr(loop, "ContributionOrchestrator", Orch)
    monkeypatch.setattr(loop, "GitHubClient", lambda token: object())
    monkeypatch.setattr(loop, "_load_llm", lambda: None)
    monkeypatch.setattr(loop, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(loop, "_STOP", False)
    args = loop.build_parser().parse_args(
        ["--token", "t", "--max-runs", "1", "--interval", "1", "--kinds", "typo", "--no-create-pr"]
    )
    box = {}

    def work():
        try:
            loop.run_forever(args)
            box["ok"] = True
        except Exception as exc:
            box["error"] = repr(exc)

    thread = threading.Thread(target=work)
    thread.start()
    thread.join(5)

    assert thread.is_alive() is False
    assert box.get("error") is None
    assert box.get("ok") is True
    assert seen["ran"] is True
    assert seen["main"] is False
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["run"] == 1


def _picture_hit(repo, stars):
    return {
        "success": True,
        "dry_run": True,
        "prs_created": 0,
        "error": None,
        "attempts": [
            {
                "kind": "typo",
                "success": True,
                "pr_created": False,
                "repo": repo,
                "path": "README.md",
                "typo": "recieve",
                "stars": stars,
                "reason": "dry run",
            }
        ],
    }


@pytest.mark.unit
def test_render_autopilot_picture_reads_hit_fields_from_result():
    from src.web3_typo_hunter.core.flow_picture import render_autopilot_picture

    command = "env -u PYTHONPATH ./venv311/bin/python src/scripts/web3_typo_hunter_cli.py autopilot"
    text = render_autopilot_picture(_picture_hit("acme/docs", 80), command=command, exit_code=0)

    assert "acme/docs" in text
    assert "README.md" in text
    assert "recieve" in text
    assert "star：80" in text
    assert "success：true" in text
    assert "dry_run：true" in text
    assert "prs_created：0" in text
    assert "退出码：0" in text
    assert command in text
    assert "不创建 pull request" in text
    assert "reason：dry run" in text

    created = _picture_hit("acme/docs", 80)
    created["dry_run"] = False
    created["prs_created"] = 1
    created["attempts"][0]["pr_created"] = True
    created["attempts"][0]["pr_url"] = "https://github.com/acme/docs/pull/9"
    created["attempts"][0]["reason"] = None
    opened = render_autopilot_picture(created, command=command, exit_code=0)
    assert "https://github.com/acme/docs/pull/9" in opened
    assert "这次运行创建了 1 个 pull request。" in opened
    assert "不创建 pull request" not in opened
    created["attempts"][0]["pr_url"] = "https://github.com/acme/docs/pull/10"
    moved = render_autopilot_picture(created, command=command, exit_code=0)
    assert "https://github.com/acme/docs/pull/10" in moved
    assert "https://github.com/acme/docs/pull/9" not in moved

    changed = render_autopilot_picture(_picture_hit("other/repo", 120), command=command, exit_code=0)
    assert "other/repo" in changed
    assert "star：120" in changed
    assert "acme/docs" not in changed
    assert "star：80" not in changed
    assert changed != text


@pytest.mark.unit
def test_render_autopilot_picture_states_rate_limit_failure():
    from src.web3_typo_hunter.core.flow_picture import render_autopilot_picture

    result = {
        "success": False,
        "dry_run": True,
        "prs_created": 0,
        "error": "rate limit",
        "attempts": [
            {
                "kind": "typo",
                "success": False,
                "pr_created": False,
                "reason": "rate limit",
                "error": "rate limit",
            }
        ],
    }
    text = render_autopilot_picture(result, command="autopilot", exit_code=0)
    assert "success：false" in text
    assert "rate limit" in text
    assert "no in-threshold typo" not in text


@pytest.mark.unit
def test_render_autopilot_picture_empty_hit_keeps_exact_reason():
    from src.web3_typo_hunter.core.flow_picture import render_autopilot_picture

    result = {
        "success": True,
        "dry_run": True,
        "prs_created": 0,
        "error": None,
        "attempts": [
            {
                "kind": "typo",
                "success": True,
                "pr_created": False,
                "repo": None,
                "reason": "no in-threshold typo",
            }
        ],
    }
    text = render_autopilot_picture(result, command="autopilot", exit_code=0)
    assert "no in-threshold typo" in text
    assert "acme/docs" not in text
    assert "magic-wormhole" not in text
    assert "仓库：" not in text


@pytest.mark.unit
def test_render_autopilot_picture_exit_code_and_redacts_tokens():
    from src.web3_typo_hunter.core.flow_picture import render_autopilot_picture

    result = {
        "success": False,
        "dry_run": True,
        "prs_created": 0,
        "error": "rejected github_pat_ABCDEFGHIJKLMNOP and sk-TESTSECRET",
        "attempts": [],
    }
    command = "autopilot --token ghp_TESTTOKENVALUE"
    text = render_autopilot_picture(result, command=command, exit_code=7)
    assert "退出码：7" in text
    assert "ghp_" not in text
    assert "github_pat_" not in text
    assert "sk-" not in text
    assert "[redacted]" in text

    other = render_autopilot_picture(result, command="autopilot", exit_code=3)
    assert "退出码：3" in other
    assert other != text


@pytest.mark.unit
def test_issue_search_auth_permission_and_rate_limit_fail_the_run():
    """默认 autopilot 的 issue 搜索遇到鉴权、权限或限流时，顶层 success 为 false。"""
    cases = (
        ({"message": "Requires authentication", "status_code": 401}, "authentication"),
        ({"message": "Resource not accessible by integration", "status_code": 403}, "permission"),
        ({"message": "API rate limit exceeded for this account", "status_code": 403}, "rate limit"),
    )
    for payload, reason in cases:
        class GitHub(_GitHub):
            def search_issues(self, query, sort="updated", order="desc", per_page=30, page=1):
                return payload

            def search_code(self, query, per_page=10):
                return {"items": []}

        orch = ContributionOrchestrator(github_client=GitHub())
        reviewed = orch.review_bug_issues(create_pr=False, limit=2)
        assert reviewed["success"] is False
        assert reviewed["reason"] == reason
        assert "no bug issue with an explicit, verified fix" not in reviewed["reason"]

        result = orch.run_autopilot(create_pr=False, search_limit=2, min_stars=50)
        issue = next(item for item in result["attempts"] if item["kind"] == "issue")
        assert result["success"] is False
        assert result["dry_run"] is True
        assert result["prs_created"] == 0
        assert result["error"] == reason
        assert issue["success"] is False
        assert issue["reason"] == reason
        assert "no bug issue with an explicit, verified fix" not in json.dumps(issue)
        typo = next(item for item in result["attempts"] if item["kind"] == "typo")
        assert typo["success"] is True
        assert typo["reason"] == "no in-threshold typo"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_skill_missing_token_returns_without_github(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr("src.web3_typo_hunter.core.github_client._read_gh_auth_token", lambda: "")

    def forbid(*args, **kwargs):
        raise AssertionError("missing token must not construct a GitHub client")

    monkeypatch.setattr("src.web3_typo_hunter.core.GitHubClient", forbid)

    import importlib
    import sys

    sys.modules.pop("app.agent.runtime", None)
    runtime_mod = importlib.import_module("app.agent.runtime")
    runtime = object.__new__(runtime_mod.TypeAgentRuntime)
    skill = await runtime._execute_web3_skill("web3_autopilot", {})
    assert skill["success"] is False
    assert skill["error"] == "missing github token"


@pytest.mark.unit
def test_blocked_or_closed_repo_is_skipped_next_run(tmp_path, monkeypatch):
    """维护者关掉或拉黑后，下一轮不再对同一仓库 fork。"""
    import src.web3_typo_hunter.core.pr_history as history

    ledger = tmp_path / "autopilot_pr_history.jsonl"
    monkeypatch.setattr(history, "LEDGER_PATH", ledger)
    # acme/blocked 星标给高一点：本用例要覆盖的是「先被拒、记下来、下一轮不再 fork」，
    # 需要它先被尝试；排序本身（含星标与仓级战绩）另有专门用例。
    github = _SearchGitHub([
        {"path": "NEWS.md", "repository": {"full_name": "acme/blocked", "fork": False, "stargazers_count": 90}},
        {"path": "README.md", "repository": {"full_name": "acme/fresh", "fork": False, "stargazers_count": 80}},
    ])
    calls = _bind_writes(github)
    forked = []
    original_fork = github.create_fork

    def create_fork(owner, repo):
        forked.append(f"{owner}/{repo}")
        return original_fork(owner, repo)

    def create_pull_request(**kwargs):
        calls["pr"] += 1
        target = forked[-1]
        if target == "acme/blocked":
            return {
                "success": False,
                "message": '{"message":"Validation Failed","errors":[{"message":"user is blocked"}]}',
            }
        return {"success": True, "html_url": "https://github.com/acme/fresh/pull/3", "number": 3}

    github.create_fork = create_fork
    github.create_pull_request = create_pull_request

    def get_pull_requests(owner, repo, state="all", per_page=30):
        return []

    github.get_pull_requests = get_pull_requests
    orch = ContributionOrchestrator(github_client=github)

    first = orch.contribute_known_typos(create_pr=True, limit=5, min_stars=50)
    # 被拉黑的仓库记下来后，同一轮继续找下一个，所以这次返回的是新仓库的 PR。
    assert first["pr_created"] is True
    assert first["repo"] == "acme/fresh"
    assert forked == ["acme/blocked", "acme/fresh"]

    forked.clear()
    second = orch.contribute_known_typos(create_pr=True, limit=5, min_stars=50)
    # 下一轮被拉黑的仓库直接跳过，不再 fork。
    assert second["pr_created"] is True
    assert second["repo"] == "acme/fresh"
    assert forked == ["acme/fresh"]


@pytest.mark.unit
def test_maintainer_closed_pr_skips_repo_without_forking():
    """本账号已被维护者关掉的同一错词 PR，不再 fork 这个仓库。"""
    github = _SearchGitHub([
        {"path": "NEWS.md", "repository": {"full_name": "acme/closed", "fork": False, "stargazers_count": 80}},
        {"path": "README.md", "repository": {"full_name": "acme/fresh", "fork": False, "stargazers_count": 90}},
    ])
    github.closed_prs = {
        "acme/closed": [{
            "number": 4,
            "state": "closed",
            "user": {"login": "bot"},
            "title": "Fix typo: recieve → receive in NEWS.md",
        }]
    }
    calls = _bind_writes(github)
    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=True, limit=5, min_stars=50
    )

    assert result["pr_created"] is True
    assert result["repo"] == "acme/fresh"
    assert calls["fork"] == 1
    assert "acme/closed" not in github.fetched[0] if github.fetched else True


@pytest.mark.unit
def test_blocked_pull_request_states_the_github_reason():
    github = _SearchGitHub([
        {"path": "NEWS.md", "repository": {"full_name": "acme/docs", "fork": False, "stargazers_count": 80}},
    ])
    calls, create_fork, create_branch, put_file, _ignored = _writes()

    def create_pull_request(**kwargs):
        calls["pr"] += 1
        return {
            "success": False,
            "message": '{"message":"Validation Failed","errors":[{"message":"user is blocked"}]}',
        }

    github.create_fork = create_fork
    github.create_branch = create_branch
    github.put_file = put_file
    github.create_pull_request = create_pull_request
    result = ContributionOrchestrator(github_client=github).run_autopilot(
        kinds=["typo"], create_pr=True, search_limit=2, min_stars=50
    )

    assert result["success"] is False
    assert result["dry_run"] is False
    assert result["prs_created"] == 0
    assert "user is blocked" in result["error"]
    assert result["error"] != "code search failed"
    assert calls == {"fork": 1, "branch": 1, "put": 1, "pr": 1, "path": "NEWS.md", "content": "Please receive this update.\n"}
    typo = result["attempts"][0]
    assert typo["repo"] == "acme/docs"
    assert typo["typo"] == "recieve"
    assert typo["stars"] == 80
    assert typo.get("pr_url") in (None, "")


@pytest.mark.unit
def test_render_states_blocked_submission_from_the_result():
    from src.web3_typo_hunter.core.flow_picture import render_autopilot_picture

    result = {
        "success": False,
        "dry_run": False,
        "prs_created": 0,
        "error": "code search failed",
        "attempts": [
            {
                "kind": "typo",
                "success": False,
                "pr_created": False,
                "repo": "magic-wormhole/magic-wormhole",
                "path": "NEWS.md",
                "typo": "recieve",
                "stars": 23052,
                "message": (
                    '{"message":"Validation Failed","errors":[{"resource":"Issue","code":"custom",'
                    '"field":"user","message":"user is blocked"}],"status":"422"}'
                ),
            }
        ],
    }
    text = render_autopilot_picture(result, command="autopilot", exit_code=0)
    message = result["attempts"][0]["message"]
    assert f"- 原因：{message}" in text
    assert f"- error：{message}" in text
    assert "user is blocked" in text
    assert "422" in text
    assert "code search failed" not in text
    assert "magic-wormhole/magic-wormhole" in text
    assert "NEWS.md" in text
    assert "recieve" in text
    assert "star：23052" in text
    assert "prs_created：0" in text
    assert "这次运行创建了" not in text
    result["attempts"][0]["message"] = message.replace("user is blocked", "user is blocked again")
    changed = render_autopilot_picture(result, command="autopilot", exit_code=0)
    assert "user is blocked again" in changed
    assert "user is blocked" in changed
    assert changed != text


def _bind_writes(github):
    calls, create_fork, create_branch, put_file, create_pull_request = _writes()
    github.create_fork = create_fork
    github.create_branch = create_branch
    github.put_file = put_file
    github.create_pull_request = create_pull_request
    return calls


@pytest.mark.unit
def test_same_file_same_typo_open_pr_blocks_writes():
    """列表接口只有 changed_files 计数。文件名和 patch 必须来自下一次查询。"""
    listed = {
        "number": 7,
        "state": "open",
        "user": {"login": "alice"},
        "title": "Fix spelling",
        "body": "recieve → receive",
        "changed_files": 1,
    }
    assert "files" not in listed
    assert isinstance(listed["changed_files"], int)
    github = _SearchGitHub([
        {"path": "README.md", "repository": {"full_name": "acme/docs", "fork": False, "stargazers_count": 80}},
    ])
    github.open_prs = {"acme/docs": [listed]}
    queried = []

    def get_pull_request_files(owner, repo, number):
        queried.append((owner, repo, number))
        return [{
            "filename": "README.md",
            "patch": "@@ -1 +1 @@\n-Please recieve this\n+Please receive this\n",
        }]

    github.get_pull_request_files = get_pull_request_files
    calls = _bind_writes(github)
    result = ContributionOrchestrator(github_client=github).run_autopilot(
        kinds=["typo"], create_pr=True, max_prs=1, search_limit=2, min_stars=50
    )

    assert queried == [("acme", "docs", 7)]
    assert result["success"] is True
    assert result["prs_created"] == 0
    assert "重复" in result["attempts"][0]["reason"]
    assert result["attempts"][0]["repo"] == "acme/docs"
    assert result["attempts"][0]["path"] == "README.md"
    assert result["attempts"][0]["typo"] == "recieve"
    assert calls["fork"] == calls["branch"] == calls["put"] == calls["pr"] == 0
    assert github.fetched == []


@pytest.mark.unit
def test_listed_pull_without_number_does_not_write():
    """评审复现的列表形状没有 files，也没有编号时不能继续 fork。"""
    listed = {
        "state": "open",
        "title": "Fix spelling",
        "body": "recieve → receive",
        "changed_files": 1,
    }
    assert "files" not in listed
    assert isinstance(listed["changed_files"], int)
    github = _SearchGitHub([
        {"path": "README.md", "repository": {"full_name": "acme/docs", "fork": False, "stargazers_count": 80}},
    ])
    github.open_prs = {"acme/docs": [listed]}

    def get_pull_request_files(owner, repo, number):
        raise AssertionError("没有编号时不能假装已经核对过文件")

    github.get_pull_request_files = get_pull_request_files
    calls = _bind_writes(github)
    result = ContributionOrchestrator(github_client=github).run_autopilot(
        kinds=["typo"], create_pr=True, max_prs=1, search_limit=2, min_stars=50
    )

    assert result["success"] is False
    assert result["prs_created"] == 0
    assert calls["fork"] == calls["branch"] == calls["put"] == calls["pr"] == 0
    assert github.fetched == []


@pytest.mark.unit
def test_open_pr_on_another_file_still_submits_once():
    listed_open = {
        "number": 8,
        "state": "open",
        "user": {"login": "alice"},
        "title": "Fix typo: recieve → receive in README.md",
        "body": "recieve",
        "changed_files": 1,
    }
    assert "files" not in listed_open
    github = _SearchGitHub([
        {"path": "README.md", "repository": {"full_name": "acme/docs", "fork": False, "stargazers_count": 80}},
    ])
    github.open_prs = {
        "acme/docs": [
            {
                "number": 3,
                "state": "closed",
                "user": {"login": "alice"},
                "title": "Fix typo: recieve → receive in README.md",
                "body": "recieve",
                "changed_files": 1,
            },
            listed_open,
        ]
    }
    queried = []

    def get_pull_request_files(owner, repo, number):
        queried.append(number)
        if number == 3:
            return [{"filename": "README.md", "patch": "recieve"}]
        return [{"filename": "OTHER.md", "patch": "Please recieve this"}]

    github.get_pull_request_files = get_pull_request_files
    calls = _bind_writes(github)
    result = ContributionOrchestrator(github_client=github).run_autopilot(
        kinds=["typo"], create_pr=True, max_prs=1, search_limit=2, min_stars=50
    )

    assert queried == [8]
    assert result["success"] is True
    assert result["prs_created"] == 1
    assert result["attempts"][0]["pr_url"] == "https://github.com/acme/docs/pull/9"
    assert calls["fork"] == calls["branch"] == calls["put"] == calls["pr"] == 1


@pytest.mark.unit
def test_own_open_pr_skips_that_repo_and_still_submits_another():
    github = _SearchGitHub([
        {"path": "MINE.md", "repository": {"full_name": "acme/mine", "fork": False, "stargazers_count": 80}},
        {"path": "FRESH.md", "repository": {"full_name": "acme/fresh", "fork": False, "stargazers_count": 90}},
    ])
    github.open_prs = {
        "acme/mine": [{
            "number": 4,
            "state": "open",
            "user": {"login": "Bot"},
            "title": "docs",
            "body": "unrelated",
            "changed_files": 1,
        }]
    }
    github.get_pull_request_files = lambda owner, repo, number: [
        {"filename": "OTHER.md", "patch": "unrelated"}
    ]
    calls = _bind_writes(github)
    owners = []
    original_fork = github.create_fork

    def create_fork(owner, repo):
        owners.append(f"{owner}/{repo}")
        return original_fork(owner, repo)

    github.create_fork = create_fork
    result = ContributionOrchestrator(github_client=github).run_autopilot(
        kinds=["typo"], create_pr=True, max_prs=1, search_limit=2, min_stars=50
    )

    assert result["success"] is True
    assert result["prs_created"] == 1
    assert owners == ["acme/fresh"]
    assert calls["pr"] == 1
    # 聚合收集会重复读同一文件，取去重后的首读即可。
    assert github.fetched[0] == "acme/fresh:FRESH.md"
    assert all(p == "acme/fresh:FRESH.md" for p in github.fetched)


@pytest.mark.unit
def test_pull_list_auth_permission_and_rate_limit_do_not_write():
    payloads = (
        ({"message": "Requires authentication", "status_code": 401}, "authentication"),
        ({"message": "Resource not accessible by integration", "status_code": 403}, "permission"),
        ({"message": "API rate limit exceeded for this account", "status_code": 403}, "rate limit"),
    )
    for payload, reason in payloads:
        github = _SearchGitHub([
            {"path": "README.md", "repository": {"full_name": "acme/docs", "fork": False, "stargazers_count": 80}},
        ])
        calls = _bind_writes(github)

        def get_pull_requests(owner, repo, state="open", per_page=30, _payload=payload):
            return _payload

        def get_file_content(owner, repo, path):
            raise AssertionError("list failure must not read the file")

        github.get_pull_requests = get_pull_requests
        github.get_file_content = get_file_content
        result = ContributionOrchestrator(github_client=github).run_autopilot(
            kinds=["typo"], create_pr=True, max_prs=1, search_limit=2, min_stars=50
        )
        assert result["success"] is False
        assert result["prs_created"] == 0
        assert result["error"] == reason
        assert result["attempts"][0]["reason"] == reason
        assert calls["fork"] == calls["branch"] == calls["put"] == calls["pr"] == 0


@pytest.mark.unit
def test_pull_files_auth_permission_and_rate_limit_do_not_write():
    payloads = (
        ({"message": "Requires authentication", "status_code": 401}, "authentication"),
        ({"message": "Resource not accessible by integration", "status_code": 403}, "permission"),
        ({"message": "API rate limit exceeded for this account", "status_code": 403}, "rate limit"),
    )
    for payload, reason in payloads:
        github = _SearchGitHub([
            {"path": "README.md", "repository": {"full_name": "acme/docs", "fork": False, "stargazers_count": 80}},
        ])
        github.open_prs = {
            "acme/docs": [{
                "number": 4,
                "state": "open",
                "user": {"login": "alice"},
                "title": "Fix spelling",
                "body": "recieve → receive",
                "changed_files": 1,
            }]
        }
        calls = _bind_writes(github)
        queried = []

        def get_pull_request_files(owner, repo, number, _payload=payload):
            queried.append(number)
            return _payload

        def get_file_content(owner, repo, path):
            raise AssertionError("files failure must not read the repository file")

        github.get_pull_request_files = get_pull_request_files
        github.get_file_content = get_file_content
        result = ContributionOrchestrator(github_client=github).run_autopilot(
            kinds=["typo"], create_pr=True, max_prs=1, search_limit=2, min_stars=50
        )
        assert queried == [4]
        assert result["success"] is False
        assert result["prs_created"] == 0
        assert result["error"] == reason
        assert result["attempts"][0]["reason"] == reason
        assert calls["fork"] == calls["branch"] == calls["put"] == calls["pr"] == 0


@pytest.mark.unit
def test_below_threshold_stars_do_not_list_or_write():
    github = _SearchGitHub([
        {"path": "LOW.md", "repository": {"full_name": "acme/low", "fork": False, "stargazers_count": 49}},
    ])
    calls = _bind_writes(github)

    def get_pull_requests(owner, repo, state="open", per_page=30):
        raise AssertionError("below-threshold stars must not list pull requests")

    github.get_pull_requests = get_pull_requests
    result = ContributionOrchestrator(github_client=github).run_autopilot(
        kinds=["typo"], create_pr=True, max_prs=1, search_limit=2, min_stars=50
    )

    assert result["success"] is True
    assert result["prs_created"] == 0
    assert result["attempts"][0]["reason"] == "no in-threshold typo"
    assert calls["fork"] == calls["branch"] == calls["put"] == calls["pr"] == 0


@pytest.mark.unit
def test_unknown_stars_do_not_list_or_write():
    github = _SearchGitHub(
        [{"path": "API.md", "repository": {"full_name": "acme/docs", "fork": False}}],
        repos={"acme/docs": {}},
    )
    calls = _bind_writes(github)

    def get_pull_requests(owner, repo, state="open", per_page=30):
        raise AssertionError("unknown stars must not list pull requests")

    github.get_pull_requests = get_pull_requests
    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=True, limit=1, min_stars=50
    )

    assert result["success"] is True
    assert result["pr_created"] is False
    assert result["reason"] == "no in-threshold typo"
    assert calls["fork"] == calls["branch"] == calls["put"] == calls["pr"] == 0


@pytest.mark.unit
def test_successive_creates_keep_both_pull_urls():
    import src.web3_typo_hunter.core.pr_history as history

    urls = [
        "https://github.com/acme/alpha/pull/11",
        "https://github.com/acme/beta/pull/12",
    ]
    seq = {"n": 0}

    def run_once():
        github = _SearchGitHub([
            {"path": "README.md", "repository": {"full_name": "acme/docs", "fork": False, "stargazers_count": 80}},
        ])
        calls = _bind_writes(github)

        def create_pull_request(**kwargs):
            calls["pr"] += 1
            url = urls[seq["n"]]
            seq["n"] += 1
            return {"success": True, "html_url": url, "number": seq["n"]}

        github.create_pull_request = create_pull_request
        result = ContributionOrchestrator(github_client=github).run_autopilot(
            kinds=["typo"], create_pr=True, max_prs=1, search_limit=1, min_stars=50
        )
        assert result["prs_created"] == 1
        assert calls["pr"] == 1
        return result

    run_once()
    run_once()
    lines = [line for line in history.LEDGER_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 2
    saved = [json.loads(line) for line in lines]
    assert [row["pr_url"] for row in saved] == urls
    assert all(row["repo"] == "acme/docs" and row["path"] == "README.md" and row["typo"] == "recieve" for row in saved)
    doc = history.DOC_PATH.read_text(encoding="utf-8")
    assert urls[0] in doc and urls[1] in doc


@pytest.mark.unit
def test_history_reader_reports_missing_pr_url_from_the_record(tmp_path, monkeypatch):
    import src.web3_typo_hunter.core.pr_history as history

    root = tmp_path / "proj"
    data = root / "data"
    data.mkdir(parents=True)
    payload = {
        "run": 7,
        "result": {
            "success": True,
            "dry_run": False,
            "prs_created": 0,
            "error": None,
            "attempts": [
                {
                    "repo": "sample/repo",
                    "kind": "typo",
                    "pr_created": False,
                    "pr_url": None,
                    "reason": None,
                }
            ],
        },
    }
    (data / "autopilot_state.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(history, "discover_root", lambda: root)
    monkeypatch.setattr(history, "LEDGER_PATH", data / "autopilot_pr_history.jsonl")
    text = history.render_saved_pr_history()

    assert "没有保存到 PR 地址" in text
    assert "sample/repo" in text
    assert "prs_created: 0" in text
    assert "https://github.com/" not in text
    for secret in ("ghp_", "gho_", "ghs_", "github_pat_", "sk-"):
        assert secret not in text


@pytest.mark.unit
def test_get_pull_requests_returns_error_payload():
    from src.web3_typo_hunter.core.github_client import GitHubClient

    client = GitHubClient(token="t")
    client._make_request = lambda *args, **kwargs: {"message": "Requires authentication", "status_code": 401}
    assert client.get_pull_requests("acme", "docs")["status_code"] == 401
    client._make_request = lambda *args, **kwargs: [{"number": 1}]
    assert client.get_pull_requests("acme", "docs") == [{"number": 1}]
    client._make_request = lambda *args, **kwargs: {"message": "Requires authentication", "status_code": 401}
    assert client.get_pull_request_files("acme", "docs", 7)["status_code"] == 401
    client._make_request = lambda *args, **kwargs: [{"filename": "README.md", "patch": "recieve"}]
    assert client.get_pull_request_files("acme", "docs", 7)[0]["filename"] == "README.md"


@pytest.mark.unit
def test_history_reader_takes_path_and_typo_only_from_the_same_log(tmp_path, monkeypatch):
    import src.web3_typo_hunter.core.pr_history as history

    root = tmp_path / "proj"
    log_dir = root / "src" / "results"
    log_dir.mkdir(parents=True)
    (log_dir / "web3_typo_hunter_one.log").write_text(
        "已提交: Fix typo: recieve → receive in API.md\n"
        "PR 创建成功: https://github.com/acme/docs/pull/4\n",
        encoding="utf-8",
    )
    (log_dir / "web3_typo_hunter_many.log").write_text(
        "已提交: Fix typo: recieve → receive in API.md\n"
        "PR 创建成功: https://github.com/acme/docs/pull/5\n"
        "PR 创建成功: https://github.com/acme/docs/pull/6\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(history, "discover_root", lambda: root)
    monkeypatch.setattr(history, "LEDGER_PATH", root / "data" / "autopilot_pr_history.jsonl")
    saved = {item["pr_url"]: item for item in history.collect_saved_pull_requests(root)}

    assert saved["https://github.com/acme/docs/pull/4"]["path"] == "API.md"
    assert saved["https://github.com/acme/docs/pull/4"]["typo"] == "recieve"
    assert saved["https://github.com/acme/docs/pull/5"]["path"] is None
    assert saved["https://github.com/acme/docs/pull/6"]["typo"] is None
    text = history.render_saved_pr_history(root)
    assert "https://github.com/acme/docs/pull/4" in text
    assert "API.md" in text
    assert "recieve" in text
    for secret in ("ghp_", "github_pat_", "sk-"):
        assert secret not in text


@pytest.mark.unit
def test_history_reader_skips_unit_fixture_log(tmp_path, monkeypatch):
    import src.web3_typo_hunter.core.pr_history as history

    root = tmp_path / "proj"
    data = root / "data"
    log_dir = root / "src" / "results"
    data.mkdir(parents=True)
    log_dir.mkdir(parents=True)
    (data / "autopilot_state.json").write_text(json.dumps({
        "run": 51,
        "result": {
            "success": True,
            "dry_run": False,
            "prs_created": 0,
            "error": None,
            "attempts": [{
                "repo": "magic-wormhole/magic-wormhole",
                "kind": "typo",
                "pr_created": False,
                "pr_url": None,
                "reason": None,
            }],
        },
    }), encoding="utf-8")
    stamp = "2026-07-03 19:11:18"
    (log_dir / "web3_typo_hunter_fixture.log").write_text(
        f"{stamp} - web3_typo_hunter - INFO - upstream/repo 需要外部贡献，先 fork …\n"
        f"{stamp} - web3_typo_hunter - INFO - 克隆仓库: https://github.com/me/repo.git\n"
        f"{stamp} - web3_typo_hunter - INFO - PR 创建成功: https://github.com/upstream/repo/pull/1\n",
        encoding="utf-8",
    )
    (log_dir / "web3_typo_hunter_real.log").write_text(
        "2026-10-26 18:35:02 - web3_typo_hunter - INFO - 克隆仓库\n"
        "2026-10-26 18:35:47 - web3_typo_hunter - INFO - 已提交: Fix typo: recieve → receive in API.md\n"
        "2026-10-26 18:35:58 - web3_typo_hunter - INFO - PR 创建成功: "
        "https://github.com/easytarget/esp32-cam-webserver/pull/334\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(history, "discover_root", lambda: root)
    monkeypatch.setattr(history, "LEDGER_PATH", data / "autopilot_pr_history.jsonl")
    text = history.render_saved_pr_history(root)

    assert "https://github.com/upstream/repo/pull/1" not in text
    assert "https://github.com/easytarget/esp32-cam-webserver/pull/334" in text
    assert "magic-wormhole/magic-wormhole" in text
    assert "没有保存到 PR 地址" in text
    assert "prs_created: 0" in text
    for secret in ("ghp_", "github_pat_", "sk-"):
        assert secret not in text


@pytest.mark.unit
def test_typo_counting_skips_link_text_paths_and_fenced_code():
    """干跑实测（2026-12-30）：36 词首批命中里 10 个词的命中其实是项目名/资源文件名
    （``mona-lisa-suprise.gif`` 图片、``[seperate](url)`` 链接、围栏里的 SQL 列名），
    这些改了只断链或改坏示例代码，必须在「计数」与「替换」两处都跳过。"""
    text = (
        "Fix the seperate thing.\n"                       # 正文 → 数到、替换
        "[seperate link](https://example.com/a)\n"        # 链接文案 → 跳过
        "![alt suprise](docs/img/x-suprise.gif)\n"        # 图片 alt 是链接文案 → 跳过
        "```\nadress = 'seperate'\n```\n"                 # 围栏代码块 → 跳过
        "ptr is adress value\n"                           # 正文 → 数到、替换
    )
    github = _SearchGitHub([], file_text=text)
    orch = ContributionOrchestrator(github_client=github)
    files, errors = orch._count_typos_in_files("acme", "docs", ["doc.md"])
    assert errors == []
    assert files["doc.md"]["seperate"] == 1
    assert files["doc.md"]["adress"] == 1
    assert "suprise" not in files["doc.md"]

    fixes = orch._collect_repo_typo_fixes(
        "acme", "docs", "doc.md", text, "seperate", "separate", known_files=["doc.md"]
    )
    assert len(fixes) == 1
    assert fixes[0]["typos_fixed"] == 2
    body = fixes[0]["content"]
    assert "Fix the separate thing." in body
    assert "ptr is address value" in body
    # 被跳过的三处原样保留（否则就是断链/改坏示例）
    assert "[seperate link](https://example.com/a)" in body
    assert "x-suprise.gif" in body
    assert "adress = 'seperate'" in body


@pytest.mark.unit
def test_collect_repo_typo_fixes_also_rewrites_capitalized_variants():
    """大小写变体也必须真的被替换：只换小写却把 Recieve 算进 count，
    会让 after == before 被当成「没改动」整文件丢掉（2026-11-12 那轮 typo 空手而归的成因之一）。"""
    github = _SearchGitHub([])
    orch = ContributionOrchestrator(github_client=github)
    content = "3. Recieve object/model/bloc by calling Provider.of\n4. recieve this update\n"

    fixes = orch._collect_repo_typo_fixes("acme", "docs", "page5.md", content, "recieve", "receive")

    assert len(fixes) == 1
    assert fixes[0]["path"] == "page5.md"
    assert fixes[0]["typos_fixed"] == 2
    assert "Recieve" not in fixes[0]["content"]
    assert "Receive object" in fixes[0]["content"]
    assert "receive this update" in fixes[0]["content"]


@pytest.mark.unit
def test_known_typo_below_bundle_threshold_is_reported_not_swallowed(monkeypatch):
    """低于聚合阈值时不提 PR，但要把仓库带回账本，不能显示成一条 repo=null 的空记录。"""
    github = _SearchGitHub(
        [{"path": "TODO.md", "repository": {"full_name": "acme/todo", "fork": False, "stargazers_count": 80}}],
        file_text="only one recieve here\n",
    )
    calls, create_fork, create_branch, put_file, create_pull_request = _writes()
    github.create_fork = create_fork
    github.create_branch = create_branch
    github.put_file = put_file
    github.create_pull_request = create_pull_request
    # 文件里 autouse 夹具把阈值调成了 1；这里显式用生产阈值 3 才测得到这条路径。
    monkeypatch.setenv("PR_MIN_TYPOS", "3")
    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=True, limit=2, min_stars=50
    )

    assert result["success"] is True
    assert result["pr_created"] is False
    assert result["repo"] == "acme/todo"
    assert result["path"] == "TODO.md"
    assert "at least 3" in result["reason"]


@pytest.mark.unit
def test_two_typos_at_high_star_repo_goes_through_submit_not_swallowed(monkeypatch):
    """与闸门替代通道同口径：≥500 星仓找到 2 处就该走到提交，
    不能被编排层的 3 处硬阈值提前扔掉（否则闸门愿意放行的候选在漏斗上层就消失了）。"""
    github = _SearchGitHub(
        [{"path": "page5.md", "repository": {"full_name": "kaosat-dev/Blenvy", "fork": False, "stargazers_count": 854}}],
        file_text="3. Recieve object/model\n4. recieve this update\n",
    )
    calls, create_fork, create_branch, put_file, create_pull_request = _writes()
    github.create_fork = create_fork
    github.create_branch = create_branch
    github.put_file = put_file
    github.create_pull_request = create_pull_request
    # autouse 夹具把 _load_pr_thresholds 调成 1；显式用生产阈值 3 才能验证替代通道。
    monkeypatch.setenv("PR_MIN_TYPOS", "3")

    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=True, limit=2, min_stars=50
    )

    assert result["success"] is True
    assert "at least 3" not in str(result.get("reason", ""))
    # 真的走到了写入：fork/branch/写文件/开 PR 各一次。
    assert calls["fork"] == 1
    assert calls["put"] == 1
    assert calls["pr"] == 1
    assert result["pr_created"] is True
    assert result["value_grade"] in {"A", "B", "C"}
    assert result["value_score"] >= 36
    assert len(result["paths"]) == 1


@pytest.mark.unit
def test_known_typo_prefers_repo_that_was_merged_before(monkeypatch):
    """真实场景：两个仓星标/处数完全一样，只有一个被合并过 —— 先提那个。

    这是「把有战绩的仓排在有希望的仓前面」在编排层的落地，光有排序单测不够：
    编排层若在循环里自己算分，这个偏好就丢了。
    """
    import src.web3_typo_hunter.core.pr_memory as pr_memory

    monkeypatch.setattr(
        pr_memory, "outcome_by_repo",
        lambda: {"acme/proven": {"merged": 2, "rejected": 0, "pending": 0}},
    )
    items = [
        {"path": "A.md", "repository": {"full_name": "acme/proven", "fork": False, "stargazers_count": 50}},
        {"path": "B.md", "repository": {"full_name": "acme/fresh", "fork": False, "stargazers_count": 50}},
    ]
    github = _SearchGitHub(items)
    github.create_fork = lambda owner, repo: __import__(
        "src.web3_typo_hunter.core.github_client", fromlist=["ForkResult"]
    ).ForkResult(success=True, fork_owner="bot", fork_full_name=f"bot/{repo}")
    github.create_branch = lambda owner, repo, branch, from_sha: True
    github.put_file = lambda owner, repo, path, content, message, sha, branch: {"success": True}
    github.create_pull_request = lambda **kwargs: {
        "success": True, "html_url": "https://github.com/x/y/pull/9", "number": 9,
    }

    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=True, limit=1, min_stars=0
    )

    assert result["pr_created"] is True
    assert result["repo"] == "acme/proven"


@pytest.mark.unit
def test_known_typo_skips_repo_that_only_got_rejected(monkeypatch):
    """只在账本里被拒过、从没被合并过的仓，即便改动更漂亮也要排到后面。

    与 ``test_known_typo_prefers_repo_that_was_merged_before`` 成对：一个抬升、
    一个降权，证明编排层真的在用仓级战绩，而不是碰巧按文件名排序。
    """
    import src.web3_typo_hunter.core.pr_memory as pr_memory

    monkeypatch.setattr(
        pr_memory, "outcome_by_repo",
        lambda: {"acme/burned": {"merged": 0, "rejected": 2, "pending": 0}},
    )
    items = [
        {"path": "A.md", "repository": {"full_name": "acme/burned", "fork": False, "stargazers_count": 50}},
        {"path": "B.md", "repository": {"full_name": "acme/clean", "fork": False, "stargazers_count": 50}},
    ]
    github = _SearchGitHub(items)
    github.create_fork = lambda owner, repo: __import__(
        "src.web3_typo_hunter.core.github_client", fromlist=["ForkResult"]
    ).ForkResult(success=True, fork_owner="bot", fork_full_name=f"bot/{repo}")
    github.create_branch = lambda owner, repo, branch, from_sha: True
    github.put_file = lambda owner, repo, path, content, message, sha, branch: {"success": True}
    github.create_pull_request = lambda **kwargs: {
        "success": True, "html_url": "https://github.com/x/y/pull/9", "number": 9,
    }

    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=True, limit=1, min_stars=0
    )

    assert result["repo"] == "acme/clean"


# --------------------------------------------------------------------------- #
# 自有仓扫描路径（2027-01-02 新增）：发现侧从「全球搜索碰运气」改为「先扫可写仓」
# --------------------------------------------------------------------------- #

class _OwnedGitHub(_SearchGitHub):
    """可写仓扫描用的假客户端：git trees 只给 README，文件内容可指定。"""

    def __init__(self, docs=None, *, file_text="Please recieve this update.\n", stars=300):
        super().__init__([])
        self.docs = docs if docs is not None else ["README.md"]
        self.file_text = file_text
        self.stars = stars
        self.tree_calls = []

    def get_repository(self, owner, repo):
        info = self.repos.get(f"{owner}/{repo}")
        if isinstance(info, dict):
            return info
        return {"full_name": f"{owner}/{repo}", "stargazers_count": self.stars,
                "default_branch": "main", "permissions": {"push": True}}

    def _make_request(self, method, url, **kwargs):
        self.tree_calls.append(url)
        if "git/trees" not in url:
            return {}
        return {"truncated": False,
                "tree": [{"path": path, "type": "blob"} for path in self.docs]}

    def get_file_content(self, owner, repo, path):
        self.fetched.append(f"{owner}/{repo}:{path}")
        return self.file_text


@pytest.fixture
def _writable(monkeypatch):
    """注入「这些仓我们确实有写权限」并清掉进程内缓存，隔离每条用例。"""
    import src.web3_typo_hunter.core.contributable_repos as contributable

    def _inject(repos):
        monkeypatch.setenv(contributable.ENV_WRITABLE_LIST, ",".join(repos))
        # autouse 夹具默认关掉了 push 权限查询（走 opt-in 白名单）。这里要测的是
        # 「根据可写清单扫描自有仓」，得把它打开，否则整条自有仓路径根本不参与。
        monkeypatch.delenv(contributable.ENV_DISABLE, raising=False)
        contributable.reset_writable_cache()
        contributable.reset_push_cache()

    yield _inject
    contributable.reset_writable_cache()
    contributable.reset_push_cache()


@pytest.mark.unit
def test_owned_scan_goes_straight_to_submit_without_global_search(monkeypatch, _writable):
    """自有仓命中 → 直接使用提交收尾通道：不跑 36 次 code search，也不触网。"""
    _writable(["acme/todo"])
    # 854 星走组合阈值的高星替代通道：2 处就够（与闸门同一口径，见 meets_bundle_threshold）
    github = _OwnedGitHub(file_text="3. Recieve object/model\n4. recieve this update\n", stars=854)
    search_calls = []

    def counting_search(query, per_page=10):
        search_calls.append(query)
        return {"items": []}

    github.search_code = counting_search
    calls, create_fork, create_branch, put_file, create_pull_request = _writes()
    github.create_fork = create_fork
    github.create_branch = create_branch
    github.put_file = put_file
    github.create_pull_request = create_pull_request
    # autouse 夹具把阈值调成 1；显式用生产阈值 3 才验证得到「2 处也走提交」
    monkeypatch.setenv("PR_MIN_TYPOS", "3")

    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=True, limit=2, min_stars=50
    )

    assert result["discovery"] == "owned_repo_scan"
    assert result["repo"] == "acme/todo"
    assert result["typos_fixed"] == 2
    assert result["pr_created"] is True
    assert calls["fork"] == calls["put"] == calls["pr"] == 1
    # 发现侧根本没有发起全球搜索：这是本轮「打通」的核心。
    assert search_calls == []
    assert github.tree_calls and "git/trees" in github.tree_calls[0]


@pytest.mark.unit
def test_owned_scan_falls_back_to_global_search_when_no_hit(monkeypatch, _writable):
    """自有仓没有命中 → 回退全球搜索，不能因为一条路径空手就整轮收工。"""
    _writable(["acme/clean"])
    github = _OwnedGitHub(file_text="no typos around here\n")
    github.items = [{"path": "OK.md", "repository": {
        "full_name": "acme/ok", "fork": False, "stargazers_count": 80}}]

    def search(query, per_page=10):
        if "recieve" not in query:
            return {"items": []}
        return {"items": github.items}

    def content(owner, repo, path):
        # 自有仓（acme/clean）干净、全球搜索命中的 acme/ok 有错词：
        # 这样才验证得到「第一条路径空手 → 回退搜索」。
        github.fetched.append(f"{owner}/{repo}:{path}")
        return "no typos around here\n" if repo == "clean" else "Please recieve this update.\n"

    def file_meta(owner, repo, path):
        # ``_count_typos_in_files`` 走的是 ``get_file``（带 sha 的元信息），
        # 与取正文的 ``get_file_content`` 是两条通道，这里都要按仓区分。
        return {"text": content(owner, repo, path), "sha": "abc"}

    github.search_code = search
    github.get_file_content = content
    github.get_file = file_meta

    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=False, limit=2, min_stars=50
    )

    assert result["success"] is True
    assert result["repo"] == "acme/ok"
    assert "discovery" not in result


@pytest.mark.unit
def test_owned_scan_is_skipped_when_writable_check_disabled(monkeypatch):
    """离线判定开关打开时（单测/无 token），整条自有仓路径不参与，直接走搜索。"""
    import src.web3_typo_hunter.core.contributable_repos as contributable
    import src.web3_typo_hunter.core.owned_repo_scan as owned

    monkeypatch.setenv(contributable.ENV_DISABLE, "1")
    calls = []

    def boom(*args, **kwargs):  # pragma: no cover - 不该被调用
        calls.append(args)
        raise AssertionError("离线时不该扫描可写仓")

    monkeypatch.setattr(owned, "scan_writable_repos", boom)
    github = _SearchGitHub([
        {"path": "OK.md", "repository": {"full_name": "acme/ok", "fork": False, "stargazers_count": 80}},
    ])

    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=False, limit=2, min_stars=50
    )

    assert calls == []
    assert result["repo"] == "acme/ok"


@pytest.mark.unit
def test_resolved_writable_list_reaches_ranking(monkeypatch, _writable):
    """清单必须由编排层自己解析一次，否则顺序按价值挑仓时会拿到空列表（静默空跑）。"""
    import src.web3_typo_hunter.core.contributable_repos as contributable
    from src.web3_typo_hunter.core.contribution_orchestrator import ContributionOrchestrator as Orch

    _writable([])  # 清掉缓存，但把 env 注入成空清单会被当作「已知为空」
    monkeypatch.delenv(contributable.ENV_WRITABLE_LIST, raising=False)

    def fake_list(client=None, *, refresh=False):
        contributable._WRITABLE_CACHE[:] = [{"acme/todo"}]
        contributable._WRITABLE_SOURCE[:] = ["env"]
        contributable._WRITABLE_NAMES[:] = ["acme/todo"]
        contributable._WRITABLE_STARS[:] = [{"acme/todo": 0}]
        return {"acme/todo"}

    monkeypatch.setattr(contributable, "list_writable_repos", fake_list)
    picked = Orch(github_client=_OwnedGitHub())._workable_writable_repos(
        limit=2, min_stars=0, create_pr=False
    )
    assert picked == ["acme/todo"]


@pytest.mark.unit
def test_owned_scan_and_search_share_the_same_submit_gate(monkeypatch, _writable):
    """两条发现路径共用提交收尾：同一条查重拦法对自有仓候选同样生效。"""
    _writable(["acme/taken"])
    github = _OwnedGitHub(file_text="Please recieve this update.\n")
    github.open_prs = {"acme/taken": [{"user": {"login": "bot"}}]}
    calls, *_ = _writes()
    github.create_fork = calls and (lambda owner, repo: (_ for _ in ()).throw(AssertionError("不该 fork"))
                                       )
    github.put_file = lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该写文件"))
    github.create_pull_request = lambda **k: (_ for _ in ()).throw(AssertionError("不该开 PR"))
    github.create_branch = lambda *a, **k: True

    result = ContributionOrchestrator(github_client=github).contribute_known_typos(
        create_pr=True, limit=2, min_stars=50
    )

    assert result["success"] is True
    assert result["pr_created"] is False
    assert "already exists" in result["reason"]
    assert result["repo"] == "acme/taken"
