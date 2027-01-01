"""
提交范围闸门：自己的仓库放行；别人的仓库默认拒绝，opt-in / config 白名单才放行。

2027-01-01 审计（``docs/audits/2027-01-01-product-value.md``）的结论是往陌生仓提
1~2 行修复这条路径是骚扰，所以默认改成 opt-in。这里既测 scope 判定本身，也测它
真的会拦住 ``check_candidate(repo_gate=True)`` —— 后者才是所有提交路径的实际入口。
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
    remove_optin,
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
    """账本与登录名都固定在测试里，不读本机 data/ 与真实 gh 账号。"""
    monkeypatch.setattr(pr_history, "LEDGER_PATH", tmp_path / "autopilot_pr_history.jsonl")
    monkeypatch.setattr(pr_history, "DOC_PATH", tmp_path / "saved-pr-history.md")
    monkeypatch.setenv(contribution_scope.OPTIN_PATH_ENV, str(tmp_path / "optin.jsonl"))
    monkeypatch.setenv(contribution_scope.LOGIN_ENV, "cc11001100")
    monkeypatch.setattr(pr_quality, "_load_pr_thresholds",
                        lambda: {"min_typos_for_pr": 3, "min_stars_for_pr": 100})
    monkeypatch.setattr(contribution_scope, "allowed_external_repos", lambda: [])
    # 2027-01-02 起闸门的归属判据换成 GitHub 真实 push 权限（contributable_repos）。
    # 本文件测的是 opt-in 判据本身，所以关掉 push 权限查询让它退回 opt-in；
    # 否则每条用例都会真的去翻 /user/repos（生产账号 3000+ 仓、上百秒），
    # 且本机 token 对 acme/widget 这类夹具仓的真实权限会左右断言。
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
# scope 判定本身
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_own_repo_is_allowed():
    decision = check_contributable("cc11001100/typo-master", login="CC11001100")
    assert decision.allowed is True
    assert decision.code == OWN_REPO


@pytest.mark.unit
def test_foreign_repo_is_rejected_by_default():
    decision = check_contributable("acme/widget", login="cc11001100")
    assert decision.allowed is False
    assert decision.code == NOT_OPTED_IN
    # 理由必须能被人读懂，而不是一个 code。
    assert "acme/widget" in decision.reason


@pytest.mark.unit
def test_unknown_login_rejects_foreign_repo(monkeypatch):
    """拿不到登录名时一律拒绝：身份不明就不能往别人的仓库提交。"""
    monkeypatch.setattr(contribution_scope, "_login", lambda client=None: None)
    monkeypatch.setenv(contribution_scope.LOGIN_ENV, "")
    decision = check_contributable("acme/widget", login=None)
    assert decision.allowed is False
    assert "无法确认登录账号" in decision.reason


@pytest.mark.unit
def test_known_login_allows_own_repo_without_env(monkeypatch):
    """登录名来自显式入参（调用方传入），不依赖 TYPOMASTER_GITHUB_LOGIN。"""
    monkeypatch.setenv(contribution_scope.LOGIN_ENV, "")
    decision = check_contributable("cc11001100/typo-master", login="CC11001100")
    assert decision.allowed is True
    assert decision.code == OWN_REPO


@pytest.mark.unit
def test_optin_allows_a_foreign_repo_and_is_revocable(tmp_path, monkeypatch):
    monkeypatch.setenv(contribution_scope.LOGIN_ENV, "")
    monkeypatch.setenv(contribution_scope.OPTIN_PATH_ENV, str(tmp_path / "optin.jsonl"))
    monkeypatch.setattr(contribution_scope, "_login", lambda client=None: "cc11001100")
    add_optin("acme/widget", reason="合作仓库")
    assert check_contributable("acme/widget").allowed is True
    assert check_contributable("acme/widget").code == OPTED_IN
    remove_optin("acme/widget")
    assert check_contributable("acme/widget").allowed is False


@pytest.mark.unit
def test_expired_optin_does_not_allow(tmp_path, monkeypatch):
    monkeypatch.setattr(contribution_scope, "_login", lambda client=None: "cc11001100")
    path = tmp_path / "optin.jsonl"
    path.write_text(
        '{"repo": "acme/widget", "reason": "old", "expires_at": "2000-01-01T00:00:00+00:00"}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(contribution_scope.OPTIN_PATH_ENV, str(path))
    assert check_contributable("acme/widget").allowed is False


@pytest.mark.unit
def test_config_allowlist_allows(monkeypatch):
    monkeypatch.setattr(contribution_scope, "allowed_external_repos", lambda: ["acme/widget"])
    assert check_contributable("acme/widget", login="cc11001100").allowed is True


@pytest.mark.unit
def test_user_blocklist_beats_optin(monkeypatch):
    """用户显式屏蔽优先级最高：即便 opt-in 过，也不许碰。"""
    monkeypatch.setattr(contribution_scope, "allowed_external_repos", lambda: ["acme/widget"])
    import src.web3_typo_hunter.core.repo_blocklist as repo_blocklist

    monkeypatch.setattr(repo_blocklist, "blocked_reason", lambda repo: "维护者要求停止")
    decision = check_contributable("acme/widget", login="cc11001100")
    assert decision.allowed is False
    assert decision.code == BLOCKED_BY_USER


# --------------------------------------------------------------------------- #
# 闸门接入：check_candidate(repo_gate=True)
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_gate_rejects_foreign_repo_with_stable_code():
    verdict = _candidate(repo="acme/widget", contribution_login="cc11001100")
    assert verdict.ok is False
    assert verdict.code == FOREIGN_REPO
    assert any("acme/widget" in r for r in verdict.reasons)


@pytest.mark.unit
def test_gate_allows_own_repo():
    verdict = _candidate(repo="CC11001100/typo-master", contribution_login="CC11001100")
    assert verdict.ok is True


@pytest.mark.unit
def test_gate_allows_opted_in_repo(tmp_path, monkeypatch):
    monkeypatch.setenv(contribution_scope.OPTIN_PATH_ENV, str(tmp_path / "optin.jsonl"))
    add_optin("acme/widget", reason="coop")
    verdict = _candidate(repo="acme/widget", contribution_login="cc11001100")
    assert verdict.ok is True


@pytest.mark.unit
def test_gate_off_ignores_scope():
    """repo_gate=False 是纯静态检查（离线算改动本身），不掺仓库归属。"""
    verdict = _candidate(repo="acme/widget", contribution_login="cc11001100", repo_gate=False)
    assert verdict.ok is True


@pytest.mark.unit
def test_rejection_from_maintainer_outranks_foreign_repo_code():
    """既陌生又被要求停止时，报告用维护者那句话（更需要被看见）。"""
    pr_memory.remember_rejection("acme/widget", "user is blocked", status="blocked")
    verdict = _candidate(repo="acme/widget", contribution_login="cc11001100")
    assert verdict.ok is False
    assert verdict.code == BLOCKED_BY_MAINTAINER
    assert any("blacklisted" in r for r in verdict.reasons)
