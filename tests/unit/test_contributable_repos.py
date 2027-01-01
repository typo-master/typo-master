"""
可写仓判定与自己仓扫描。

核心事实（2027-01-02 诊断）：真实账号有 3578 个可写仓（owner 251 / collaborator 367 /
organization_member 3360），而旧判定只认「owner 名等于登录名」——覆盖 7%。
这里测的是替换后的判定口径，以及**不允许**顺手放开的边界：

- 自己不拥有、也没有 push 权限的仓一律拒绝（审计结论：那是骚扰）；
- 清单分页漂移漏掉的仓，靠单仓精确复核救回来，不能因为「清单里没有」就判死；
- 判定拿不到依据时 fail closed，不靠猜。
"""

import pytest

from src.web3_typo_hunter.core import contribution_scope, contributable_repos, repo_blocklist
from src.web3_typo_hunter.core.contributable_repos import (
    BLOCKED_BY_USER,
    NOT_WRITABLE,
    OPTED_IN,
    WRITABLE,
    check_writable,
    describe,
    list_writable_repos,
    repo_push_permission,
    reset_push_cache,
    reset_writable_cache,
)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv(contribution_scope.OPTIN_PATH_ENV, str(tmp_path / "optin.jsonl"))
    monkeypatch.setenv(contribution_scope.LOGIN_ENV, "cc11001100")
    monkeypatch.delenv(contributable_repos.ENV_WRITABLE_LIST, raising=False)
    monkeypatch.delenv(contributable_repos.ENV_DISABLE, raising=False)
    monkeypatch.setattr(repo_blocklist, "blocked_reason", lambda repo: None)
    contribution_scope.reset_login_cache()
    reset_writable_cache()
    reset_push_cache()


def _fake_client(*, push=None, repos=None, login="cc11001100", public=True, boom=False):
    """最小假 client：只实现判定会用到的方法。"""

    class _Client:
        def get_repository(self, owner, repo):
            if boom:
                raise RuntimeError("network down")
            if repos is not None:
                return {"full_name": f"{owner}/{repo}", "permissions": None,
                        "private": not public, "stargazers_count": 10}
            return {"full_name": f"{owner}/{repo}",
                    "permissions": {"push": push} if push is not None else None,
                    "private": not public}

        def get_authenticated_user(self):
            return login

    return _Client()


# --------------------------------------------------------------------------- #
# 可写清单
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_list_uses_injected_env_list_and_caches(monkeypatch):
    monkeypatch.setenv(contributable_repos.ENV_WRITABLE_LIST, "Acme/Widget, acme/tool")
    assert list_writable_repos() == {"acme/widget", "acme/tool"}
    # 第二次读缓存，不再解析环境变量
    monkeypatch.setenv(contributable_repos.ENV_WRITABLE_LIST, "other/one")
    assert list_writable_repos() == {"acme/widget", "acme/tool"}
    assert list_writable_repos(refresh=True) == {"other/one"}


@pytest.mark.unit
def test_empty_injected_list_is_known_empty_not_unknown(monkeypatch):
    """显式给空清单 = 「确实一个都没有」，与「拿不到」必须区分。"""
    monkeypatch.setenv(contributable_repos.ENV_WRITABLE_LIST, "")
    assert list_writable_repos() == set()
    assert list_writable_repos() is not None


@pytest.mark.unit
def test_disable_env_reports_unknown(monkeypatch):
    monkeypatch.setenv(contributable_repos.ENV_DISABLE, "1")
    assert list_writable_repos() is None


@pytest.mark.unit
def test_api_failure_reports_unknown(monkeypatch):
    def boom(_client=None):
        raise RuntimeError("api down")

    monkeypatch.setattr(contributable_repos, "_from_api", boom)
    assert list_writable_repos() is None


# --------------------------------------------------------------------------- #
# 单仓判定
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_repo_in_writable_list_is_allowed(monkeypatch):
    monkeypatch.setenv(contributable_repos.ENV_WRITABLE_LIST, "acme/widget")
    decision = check_writable("Acme/Widget")
    assert decision.allowed is True
    assert decision.code == WRITABLE
    assert decision.via == "writable_list"


@pytest.mark.unit
def test_repo_absent_from_list_is_still_rechecked_not_condemned(monkeypatch):
    """清单分页漂移漏仓（实测漏过 cc11001100/typo-master）：必须靠单仓复核救回来。"""
    monkeypatch.setenv(contributable_repos.ENV_WRITABLE_LIST, "acme/other")
    decision = check_writable("cc11001100/typo-master", client=_fake_client(push=True))
    assert decision.allowed is True
    assert decision.via == "push_permission"


@pytest.mark.unit
def test_repo_without_push_permission_is_rejected():
    """审计结论：往没有 push 权限的陌生仓提交就是骚扰，默认拒绝。"""
    decision = check_writable("acme/widget", client=_fake_client(push=False))
    assert decision.allowed is False
    assert decision.code == NOT_WRITABLE
    assert decision.writable_known is True
    assert "opt-in" in decision.reason


@pytest.mark.unit
def test_user_blocklist_outranks_writability(monkeypatch):
    monkeypatch.setenv(contributable_repos.ENV_WRITABLE_LIST, "acme/widget")
    monkeypatch.setattr(repo_blocklist, "blocked_reason", lambda repo: "我不碰这个仓")
    decision = check_writable("acme/widget")
    assert decision.allowed is False
    assert decision.code == BLOCKED_BY_USER
    assert decision.reason == "我不碰这个仓"


@pytest.mark.unit
def test_unknown_identity_and_unknown_permission_fails_closed():
    """查不到登录名/权限时一律拒绝，并在理由里说清是「不确定」。

    判定码沿用 opt-in 口径（``not_opted_in``）：这条路径本来就没拿到 push 事实，
    不该谎称「确认不可写」；是否基于真实清单由 ``writable_known=False`` 区分。
    """
    from src.web3_typo_hunter.core.contribution_scope import NOT_OPTED_IN

    decision = check_writable("acme/widget", client=_fake_client(repos=[], login=""))
    assert decision.allowed is False
    assert decision.code == NOT_OPTED_IN
    assert decision.writable_known is False
    assert "不确定" in decision.reason or "无法确认" in decision.reason


@pytest.mark.unit
def test_optin_still_allows_when_list_unavailable(monkeypatch):
    """清单拿不到时的逃生口：显式 opt-in 仍放行，且如实标注「不是基于可写清单」。"""
    from src.web3_typo_hunter.core.contribution_scope import add_optin

    add_optin("acme/widget", reason="维护者邀请")
    # 清单不可用 + 权限查不到 → 只能退回 opt-in 判据
    decision = check_writable("acme/widget", client=_fake_client(repos=[], login=""))
    assert decision.allowed is True
    assert decision.code == OPTED_IN
    assert decision.writable_known is False


@pytest.mark.unit
def test_bad_repo_name_is_rejected():
    decision = check_writable("not-a-repo")
    assert decision.allowed is False
    assert "owner/name" in decision.reason


@pytest.mark.unit
def test_push_permission_cached_and_resettable():
    client = _fake_client(push=True)
    assert repo_push_permission("acme/widget", client=client) is True
    # 换个会说「没有」的 client：缓存命中就不该再看它
    assert repo_push_permission("acme/widget", client=_fake_client(push=False)) is True
    reset_push_cache()
    assert repo_push_permission("acme/widget", client=_fake_client(push=False)) is False


@pytest.mark.unit
def test_push_permission_returns_none_on_network_error():
    assert repo_push_permission("acme/widget", client=_fake_client(boom=True)) is None


# --------------------------------------------------------------------------- #
# describe
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_describe_reports_switches_and_never_raises(monkeypatch):
    monkeypatch.setenv(contributable_repos.ENV_WRITABLE_LIST, "acme/widget")
    info = describe("acme/widget")
    assert info["decision"]["allowed"] is True
    assert info["writable_known"] is True
    assert info["writable_count"] == 1
    assert info["writable_source"] == "env"


@pytest.mark.unit
def test_describe_survives_unknown_list(monkeypatch):
    monkeypatch.setenv(contributable_repos.ENV_DISABLE, "1")
    info = describe("acme/widget", client=_fake_client(push=False))
    assert info["decision"]["allowed"] is False
    assert info["writable_known"] is False
    assert info["writable_count"] is None
