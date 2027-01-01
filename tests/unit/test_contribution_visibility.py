"""
问答入口的「能不能碰这个仓」可见性 + 闸门 reason code 细化。

审计 2027-01-01 的教训是「选错仓比选错词更致命」：对话里至今没有任何东西告诉
用户或 agent「这个账号实际碰不了哪些仓」，只能写一次提交代码、撞上闸门才知道。
这组用例先钉住两件事：

1. ``contributable_repos.describe`` 一次给出判定 + 依据全景（登录名是否解析、
   可写清单拿不拿到、是从哪来的），``contribution_scope`` 的稳定码不变；
2. ``check_candidate(repo_gate=True)`` 对「明确不可碰」的仓库返回具体 reason_code
   —— 被用户拉黑是 ``blocked_by_user``，被维护者拒过是 ``blocked_by_maintainer``，
   不再是笼统的 ``foreign_repo``。

本文件默认打开离线开关（``TYPOMASTER_WRITABLE_CHECK=1``），让判定退回 opt-in
口径：这里测的是 reason code 与可见性，push 权限判定本身由
``test_contributable_repos.py`` 单独验证。
"""

import pytest

import src.web3_typo_hunter.core.pr_history as pr_history
from src.web3_typo_hunter.core import contribution_scope, pr_memory, pr_quality
from src.web3_typo_hunter.core.contribution_scope import (
    BLOCKED_BY_USER,
    NOT_OPTED_IN,
    OPTED_IN,
    OWN_REPO,
    add_optin,
    check_contributable,
    reset_login_cache,
)
from src.web3_typo_hunter.core.pr_quality import (
    BLOCKED_BY_MAINTAINER,
    FOREIGN_REPO,
    RECENTLY_REJECTED,
    check_candidate,
)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(pr_history, "LEDGER_PATH", tmp_path / "autopilot_pr_history.jsonl")
    monkeypatch.setattr(pr_history, "DOC_PATH", tmp_path / "saved-pr-history.md")
    monkeypatch.setenv(contribution_scope.OPTIN_PATH_ENV, str(tmp_path / "optin.jsonl"))
    monkeypatch.setenv(contribution_scope.LOGIN_ENV, "cc11001100")
    monkeypatch.setattr(pr_quality, "_load_pr_thresholds",
                        lambda: {"min_typos_for_pr": 3, "min_stars_for_pr": 100})
    monkeypatch.setattr(contribution_scope, "allowed_external_repos", lambda: [])
    # 2027-01-02 起闸门的归属判据换成 GitHub 真实 push 权限：本文件测的是
    # opt-in 判据与 reason code，关掉 push 权限查询退回 opt-in，单测不触网。
    import src.web3_typo_hunter.core.contributable_repos as contributable

    monkeypatch.setenv(contributable.ENV_DISABLE, "1")
    monkeypatch.delenv(contributable.ENV_WRITABLE_LIST, raising=False)
    contributable.reset_writable_cache()
    contributable.reset_push_cache()
    reset_login_cache()


def _candidate(**kwargs):
    defaults = dict(kind="typo", repo="acme/widget", path="README.md",
                    typos_fixed=5, files_changed=1, changed_lines=5, stars=500,
                    title="Fix some typos", body="Corrects a few spelling mistakes.",
                    repo_gate=True)
    defaults.update(kwargs)
    return check_candidate(**defaults)


# --------------------------------------------------------------------------- #
# 1. describe：判定 + 开关全景
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_describe_reports_own_repo_with_switches(monkeypatch):
    monkeypatch.setattr(contribution_scope, "allowed_external_repos", lambda: ["acme/widget"])
    add_optin("someone/thing", reason="合作方")
    described = contribution_scope.describe("CC11001100/typo-master", login="CC11001100")
    assert described["decision"]["allowed"] is True
    assert described["decision"]["code"] == OWN_REPO
    # 开关全景：登录名解析到了、名单两条来源都在、路径也在。
    assert described["login"] == "cc11001100"
    assert [r["repo"] for r in described["optin"]] == ["someone/thing"]
    assert described["config_allowlist"] == ["acme/widget"]
    assert described["optin_path"].endswith("optin.jsonl")


@pytest.mark.unit
def test_describe_reports_foreign_repo_with_reason(monkeypatch):
    described = contribution_scope.describe("acme/widget", login="cc11001100")
    assert described["decision"]["allowed"] is False
    assert described["decision"]["code"] == NOT_OPTED_IN
    assert "acme/widget" in described["decision"]["reason"]


@pytest.mark.unit
def test_describe_marks_unresolved_login(monkeypatch):
    """身份不明时如实说「没解析到」，而不是假装有登录名。"""
    monkeypatch.setattr(contribution_scope, "_login", lambda client=None: None)
    monkeypatch.setenv(contribution_scope.LOGIN_ENV, "")
    described = contribution_scope.describe("acme/widget", login=None)
    assert described["login"] is None
    assert described["decision"]["allowed"] is False
    assert described["decision"]["code"] == NOT_OPTED_IN


@pytest.mark.unit
def test_describe_opted_in_repo(monkeypatch):
    monkeypatch.setattr(contribution_scope, "allowed_external_repos", lambda: ["acme/widget"])
    described = contribution_scope.describe("acme/widget", login="cc11001100")
    assert described["decision"]["code"] == OPTED_IN


# --------------------------------------------------------------------------- #
# 2. 闸门 reason code 细化
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_user_blocklist_surfaces_blocked_by_user(monkeypatch):
    import src.web3_typo_hunter.core.repo_blocklist as repo_blocklist

    monkeypatch.setattr(repo_blocklist, "blocked_reason", lambda repo: "我自己屏蔽了这个仓")
    verdict = _candidate(repo="acme/widget", contribution_login="cc11001100")
    assert verdict.ok is False
    assert verdict.code == BLOCKED_BY_USER
    assert any("屏蔽" in r for r in verdict.reasons)


@pytest.mark.unit
def test_permanent_maintainer_block_surfaces_blocked_by_maintainer():
    pr_memory.remember_rejection("acme/widget", "user is blocked", status="blocked")
    verdict = _candidate(repo="acme/widget", contribution_login="cc11001100")
    assert verdict.ok is False
    assert verdict.code == BLOCKED_BY_MAINTAINER
    assert any("blacklisted" in r for r in verdict.reasons)


@pytest.mark.unit
def test_quiet_period_after_rejection_surfaces_recently_rejected():
    """被关过但没拉黑：30 天静默期，码不能退化成 blocked_by_maintainer。"""
    url = "https://github.com/acme/widget/pull/9"
    pr_memory.remember_pr(repo="acme/widget", pr_url=url)
    pr_memory.remember_pr_state("acme/widget", url, state="closed", merged=False,
                                reason="maintainer closed this pull request without merging")
    verdict = _candidate(repo="acme/widget", contribution_login="cc11001100")
    assert verdict.code == RECENTLY_REJECTED
    assert any("quiet until" in r for r in verdict.reasons)


@pytest.mark.unit
def test_maintainer_block_outranks_foreign_repo():
    """既陌生又被维护者拉黑：报维护者那句（更需要被看见）。"""
    pr_memory.remember_rejection("acme/widget", "user is blocked", status="blocked")
    verdict = _candidate(repo="acme/widget", contribution_login="cc11001100")
    assert verdict.code == BLOCKED_BY_MAINTAINER
    assert verdict.code != FOREIGN_REPO


@pytest.mark.unit
def test_unblocked_foreign_repo_still_says_foreign_repo():
    """没被拉黑、没被拒过的陌生仓，仍然是「我们本来就不该来」。"""
    verdict = _candidate(repo="acme/widget", contribution_login="cc11001100")
    assert verdict.code == FOREIGN_REPO


# --------------------------------------------------------------------------- #
# 3. 四种判定各自独立 / 匿名 fail closed
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_four_codes_are_independent(monkeypatch):
    """own_repo / opted_in / not_opted_in / blocked_by_user 一次全给出来。"""
    import src.web3_typo_hunter.core.repo_blocklist as repo_blocklist

    monkeypatch.setattr(contribution_scope, "allowed_external_repos", lambda: ["acme/widget"])
    monkeypatch.setattr(repo_blocklist, "blocked_reason",
                        lambda repo: "维护者要求停止" if repo.lower() == "evil/corp" else None)
    cases = {
        "cc11001100/typo-master": (True, OWN_REPO),
        "acme/widget": (True, OPTED_IN),
        "stranger/lib": (False, NOT_OPTED_IN),
        "evil/corp": (False, BLOCKED_BY_USER),
    }
    for repo, (allowed, code) in cases.items():
        decision = check_contributable(repo, login="cc11001100")
        assert (decision.allowed, decision.code) == (allowed, code), repo


@pytest.mark.unit
def test_anonymous_identity_fails_closed(monkeypatch):
    monkeypatch.setattr(contribution_scope, "_login", lambda client=None: None)
    monkeypatch.setenv(contribution_scope.LOGIN_ENV, "")
    verdict = _candidate(repo="acme/widget", contribution_login=None)
    assert verdict.ok is False
    # 身份不明时不能把陌生仓说成「被拉黑」，也不能误判成「自己的仓」。
    assert verdict.code == FOREIGN_REPO
    assert any("无法确认登录账号" in r for r in verdict.reasons)


@pytest.mark.unit
def test_own_repo_keeps_stable_code_without_token(monkeypatch):
    """显式传入登录名时不依赖任何 token / 网络，判定码仍是 own_repo。"""
    monkeypatch.setenv(contribution_scope.LOGIN_ENV, "")
    monkeypatch.setattr(contribution_scope, "_login", lambda client=None: None)
    verdict = _candidate(repo="CC11001100/typo-master", contribution_login="CC11001100")
    assert verdict.ok is True
    assert contribution_scope.check_contributable(
        "CC11001100/typo-master", login="CC11001100").code == OWN_REPO


# --------------------------------------------------------------------------- #
# 4. 对话 / 工作流响应里的 contributable 表
# --------------------------------------------------------------------------- #

@pytest.fixture
def api_client(client, monkeypatch):
    """登录态客户端 + 把「我是谁」固定成 cc11001100，不读本机 gh 账号。"""
    monkeypatch.setenv(contribution_scope.LOGIN_ENV, "cc11001100")
    monkeypatch.setattr(contribution_scope, "allowed_external_repos", lambda: [])
    # 同上：本组用例只验证响应里有没有 contributable 表，不遍历真实仓库清单。
    import src.web3_typo_hunter.core.contributable_repos as contributable

    monkeypatch.setenv(contributable.ENV_DISABLE, "1")
    monkeypatch.delenv(contributable.ENV_WRITABLE_LIST, raising=False)
    contributable.reset_writable_cache()
    contributable.reset_push_cache()
    reset_login_cache()
    return client


@pytest.mark.unit
def test_workflow_response_carries_contributable_table(api_client):
    response = api_client.post(
        "/api/v1/agent/workflows",
        json={"workflow": "single_project", "owner": "CC11001100", "repo": "typo-master"},
    )
    assert response.status_code == 200
    table = response.json()["contributable"]
    assert table is not None
    assert table["login"] == "cc11001100"
    entry = table["repos"][0]
    assert entry["repo"] == "CC11001100/typo-master"
    assert entry["allowed"] is True
    assert entry["code"] == OWN_REPO
    assert entry["switches"]["login"] == "cc11001100"
    # 判定依据是否完整、清单从哪来，必须在响应里说清：前端要能区分
    # 「确认不可写」与「拿不到清单所以不确定」。
    assert entry["switches"]["writable_known"] is False
    assert entry["switches"]["writable_source"] == "disabled"
    assert table["writable_source"] == "disabled"


@pytest.mark.unit
def test_workflow_response_explains_foreign_repo(api_client):
    response = api_client.post(
        "/api/v1/agent/workflows",
        json={"workflow": "single_project", "owner": "facebook", "repo": "react",
              "scope_repos": ["acme/widget"]},
    )
    assert response.status_code == 200
    table = response.json()["contributable"]
    codes = {r["repo"]: r["code"] for r in table["repos"]}
    assert codes == {"facebook/react": NOT_OPTED_IN, "acme/widget": NOT_OPTED_IN}
    for entry in table["repos"]:
        # 理由要能读，而不只是一个码。
        assert entry["reason"]


@pytest.mark.unit
def test_workflow_without_named_repo_returns_no_table(api_client):
    """批量工作流没点名仓库：不扫账号、不编造结论。"""
    response = api_client.post(
        "/api/v1/agent/workflows",
        json={"workflow": "batch_projects"},
    )
    assert response.status_code == 200
    assert response.json()["contributable"] is None


@pytest.mark.unit
def test_chat_response_carries_contributable_table(api_client):
    conversation = api_client.post("/api/v1/conversations", json={})
    assert conversation.status_code == 200
    conversation_id = conversation.json()["conversation_id"]
    response = api_client.post(
        f"/api/v1/conversations/{conversation_id}/messages",
        json={"message": "帮我看看 CC11001100/typo-master 有没有错词"},
    )
    assert response.status_code == 200
    table = response.json()["contributable"]
    assert table is not None
    assert table["repos"][0]["repo"] == "CC11001100/typo-master"
    assert table["repos"][0]["code"] == OWN_REPO


# --------------------------------------------------------------------------- #
# 5. 从对话文本里认出「用户点名的仓库」
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_mentioned_repos_reads_slugs_from_speech():
    from app.backend import main as main_module

    assert main_module._mentioned_repos("帮我看下 CC11001100/typo-master 的错词") == [
        "CC11001100/typo-master"
    ]


@pytest.mark.unit
def test_mentioned_repos_ignores_file_paths_and_urls():
    from app.backend import main as main_module

    assert main_module._mentioned_repos("see src/app.py and docs/guide.md") == []
    assert main_module._mentioned_repos("https://github.com/facebook/react") == []
    assert main_module._mentioned_repos("ping") == []


@pytest.mark.unit
def test_mentioned_repos_strips_revision_and_suffixes():
    from app.backend import main as main_module

    assert main_module._mentioned_repos("owner/repo@main") == ["owner/repo"]
    assert main_module._mentioned_repos("git@github.com:acme/widget.git") == ["acme/widget"]


@pytest.mark.unit
def test_mentioned_repos_dedupes_and_caps():
    from app.backend import main as main_module

    text = "a/one a/one b/two c/three"
    assert main_module._mentioned_repos(text) == ["a/one", "b/two", "c/three"]
    many = " ".join(f"o/r{i}" for i in range(30))
    assert len(main_module._mentioned_repos(many, limit=10)) == 10


@pytest.mark.unit
def test_chat_without_named_repo_returns_no_table(api_client):
    conversation = api_client.post("/api/v1/conversations", json={})
    assert conversation.status_code == 200
    conversation_id = conversation.json()["conversation_id"]
    response = api_client.post(
        f"/api/v1/conversations/{conversation_id}/messages",
        json={"message": "你好"},
    )
    assert response.status_code == 200
    assert response.json()["contributable"] is None
