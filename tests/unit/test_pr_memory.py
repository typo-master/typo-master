"""
PR 记忆库：拦截已拒绝/已堆叠的仓库，记录并回查 PR 状态。

全部使用临时账本，不触网、不写项目 data/。
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

import src.web3_typo_hunter.core.pr_history as pr_history
import src.web3_typo_hunter.core.pr_memory as memory


@pytest.fixture(autouse=True)
def _isolated_memory(tmp_path, monkeypatch):
    """把记忆账本和兼容账本都重定向到临时目录。"""
    monkeypatch.setattr(pr_history, "LEDGER_PATH", tmp_path / "autopilot_pr_history.jsonl")
    monkeypatch.setattr(pr_history, "DOC_PATH", tmp_path / "saved-pr-history.md")
    yield tmp_path


def _rows():
    path = memory.memory_path()
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.mark.unit
def test_memory_path_follows_isolated_ledger():
    """记忆账本必须落在被重定向的账本目录，不能写进项目 data/。"""
    assert memory.memory_path().name == "pr_memory.jsonl"
    assert "data" not in str(memory.memory_path().parent) or "tmp" in str(memory.memory_path())


@pytest.mark.unit
def test_first_pr_is_not_blocked():
    assert memory.should_skip_repo("acme/widget") is None


@pytest.mark.unit
def test_created_prs_beyond_pending_limit_are_skipped_when_submitting():
    for i in range(memory.MAX_PENDING_PRS_PER_REPO):
        memory.remember_pr(
            repo="acme/widget",
            pr_url=f"https://github.com/acme/widget/pull/{i + 1}",
            content_source="llm",
        )
    reason = memory.should_skip_repo("acme/widget", create_pr=True)
    assert reason and "awaiting review" in reason
    # 干跑不受待评审数限制
    assert memory.should_skip_repo("acme/widget", create_pr=False) is None


@pytest.mark.unit
def test_pending_slot_is_released_once_a_pr_merges():
    url = "https://github.com/acme/widget/pull/1"
    memory.remember_pr(repo="acme/widget", pr_url=url, content_source="llm")
    memory.remember_pr_state("acme/widget", url, state="closed", merged=True)
    assert memory.repo_memory("acme/widget")["pending"] == 0
    assert memory.should_skip_repo("acme/widget", create_pr=True) is None


@pytest.mark.unit
def test_merged_pr_titles_are_collected_for_style_learning():
    url = "https://github.com/acme/widget/pull/7"
    memory.remember_pr(repo="acme/widget", pr_url=url, title="Correct a small typo in docs")
    memory.remember_pr_state("acme/widget", url, state="closed", merged=True,
                             title="Correct a small typo in docs")
    mem = memory.repo_memory("acme/widget")
    assert mem["merged"] == 1
    assert "Correct a small typo in docs" in mem["merged_titles"]


@pytest.mark.unit
def test_closed_unmerged_pr_puts_repo_in_quiet_period():
    url = "https://github.com/acme/widget/pull/9"
    memory.remember_pr(repo="acme/widget", pr_url=url)
    memory.remember_pr_state("acme/widget", url, state="closed", merged=False,
                             reason="maintainer closed this pull request without merging")
    reason = memory.should_skip_repo("acme/widget")
    assert reason and "quiet until" in reason
    assert memory.repo_memory("acme/widget")["rejected"] == 1


@pytest.mark.unit
def test_explicit_block_is_blocked_regardless_of_dry_run():
    memory.remember_rejection("acme/widget", "user is blocked", status="blocked")
    for create_pr in (True, False):
        reason = memory.should_skip_repo("acme/widget", create_pr=create_pr)
        assert reason and reason.startswith("blacklisted")


@pytest.mark.unit
def test_rejection_reason_is_redacted_on_disk(_isolated_memory):
    memory.remember_rejection("acme/widget", "token sk-TESTSECRET leaked")
    text = memory.memory_path().read_text(encoding="utf-8")
    assert "sk-TESTSECRET" not in text
    assert "[redacted]" in text


@pytest.mark.unit
def test_template_ratio_flags_template_heavy_repos():
    for i in range(3):
        memory.remember_pr(
            repo="acme/templated",
            pr_url=f"https://github.com/acme/templated/pull/{i + 1}",
            content_source="fallback",
        )
    assert "acme/templated" in memory.template_heavy_repos()


@pytest.mark.unit
def test_legacy_rejected_row_is_honoured():
    """旧账本里的 kind=rejected 行仍应生效。"""
    legacy = memory._legacy_ledger_path()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps({"kind": "rejected", "repo": "acme/legacy", "reason": "closed earlier PR"}) + "\n",
        encoding="utf-8",
    )
    reason = memory.should_skip_repo("acme/legacy")
    assert reason and "closed earlier PR" in reason


class _FakeGitHub:
    def __init__(self, pulls):
        self.pulls = pulls
        self.calls = []

    def get_own_pull_requests(self, owner, repo, per_page=30):
        self.calls.append(f"{owner}/{repo}")
        return self.pulls.get(f"{owner}/{repo}", [])


@pytest.mark.unit
def test_refresh_pr_states_records_merge_and_close():
    gh = _FakeGitHub({
        "acme/widget": [
            {"html_url": "https://github.com/acme/widget/pull/1", "state": "closed",
             "merged_at": "2026-12-01T00:00:00Z", "title": "Fix typo in README", "comments": 0},
            {"html_url": "https://github.com/acme/widget/pull/2", "state": "closed",
             "merged_at": None, "title": "Another typo", "comments": 2,
             "state_reason": "not_planned"},
            {"html_url": "https://github.com/acme/widget/pull/3", "state": "open",
             "merged_at": None, "title": "Pending"},
        ]
    })
    memory.remember_pr(repo="acme/widget", pr_url="https://github.com/acme/widget/pull/1")
    result = memory.refresh_pr_states(gh)
    assert result["checked"] == 1
    assert result["updated"] >= 2
    rows = [r for r in _rows() if r["repo"] == "acme/widget"]
    statuses = {r["status"] for r in rows}
    assert "merged" in statuses
    assert "rejected" in statuses


@pytest.mark.unit
def test_refresh_pr_states_does_not_rewrite_terminal_states_twice():
    gh = _FakeGitHub({
        "acme/widget": [
            {"html_url": "https://github.com/acme/widget/pull/1", "state": "closed",
             "merged_at": "2026-12-01T00:00:00Z", "title": "Fix"},
        ]
    })
    memory.remember_pr(repo="acme/widget", pr_url="https://github.com/acme/widget/pull/1")
    memory.refresh_pr_states(gh)
    memory.refresh_pr_states(gh)
    merged_rows = [r for r in _rows() if r["status"] == "merged"]
    assert len(merged_rows) == 1

def _write_legacy(rows, path=None, root=None):
    path = path or memory._legacy_ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    if root is not None:
        # collect_saved_pull_requests 也读 root/data 下的旧账本；两者指同一份文件，
        # 避免测试里出现“记忆账本有、搜索范围没有”的假象。
        target = root / "data" / path.name
        if target != path:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")


@pytest.mark.unit
def test_backfill_reads_legacy_ledger_and_writes_created_rows(tmp_path):
    """历史账本里的 PR 地址要能补进记忆，否则永远查不到合并结果。"""
    _write_legacy([
        {"repo": "acme/legacy", "path": "README.md", "typo": "recieve",
         "pr_url": "https://github.com/acme/legacy/pull/12"},
    ])
    result = memory.backfill_from_history(root=tmp_path)
    assert result["backfilled"] == 1
    rows = [r for r in _rows() if r.get("pr_url") == "https://github.com/acme/legacy/pull/12"]
    assert len(rows) == 1
    assert rows[0]["status"] == "created"
    assert rows[0]["repo"] == "acme/legacy"
    assert rows[0]["typo"] == "recieve"


@pytest.mark.unit
def test_backfill_is_idempotent(tmp_path):
    _write_legacy([
        {"repo": "acme/legacy", "pr_url": "https://github.com/acme/legacy/pull/12"},
    ])
    memory.backfill_from_history(root=tmp_path)
    second = memory.backfill_from_history(root=tmp_path)
    assert second["backfilled"] == 0
    assert second["skipped"] == 1
    rows = [r for r in _rows() if r.get("pr_url") == "https://github.com/acme/legacy/pull/12"]
    assert len(rows) == 1


@pytest.mark.unit
def test_backfill_does_not_overwrite_known_terminal_state(tmp_path):
    """已经记了 merged 的 PR 不能被回填成 created，否则会重新被当成待评审。"""
    url = "https://github.com/acme/legacy/pull/12"
    memory.remember_pr(repo="acme/legacy", pr_url=url)
    memory.remember_pr_state("acme/legacy", url, state="closed", merged=True)
    _write_legacy([{"repo": "acme/legacy", "pr_url": url}])
    memory.backfill_from_history(root=tmp_path)
    statuses = [r["status"] for r in _rows() if r.get("pr_url") == url]
    assert "merged" in statuses
    assert statuses.count("created") == 1  # 只保留最初那条 created


@pytest.mark.unit
def test_backfill_recovers_repo_from_url_when_ledger_omits_it(tmp_path):
    _write_legacy([{"pr_url": "https://github.com/acme/mystery/pull/3"}], root=tmp_path)
    result = memory.backfill_from_history(root=tmp_path)
    assert result["backfilled"] == 1
    rows = [r for r in _rows() if r.get("pr_url") == "https://github.com/acme/mystery/pull/3"]
    assert rows[0]["repo"] == "acme/mystery"


@pytest.mark.unit
def test_backfill_ignores_ledger_rows_without_valid_pr_url(tmp_path):
    """旧账本里只有仓库名、没有 PR 地址的行，回填时不能凭空造 PR。"""
    _write_legacy([
        {"kind": "rejected", "repo": "acme/nourl", "reason": "closed earlier PR"},
    ])
    result = memory.backfill_from_history(root=tmp_path)
    assert result["backfilled"] == 0
    assert result["found"] == 0
    assert result["error"] is None
    assert [r for r in _rows() if r.get("repo") == "acme/nourl"] == []


@pytest.mark.unit
def test_backfill_limit_caps_writes(tmp_path):
    _write_legacy([
        {"repo": "acme/many", "pr_url": f"https://github.com/acme/many/pull/{i}"}
        for i in range(1, 5)
    ])
    result = memory.backfill_from_history(limit=2, root=tmp_path)
    assert result["found"] == 4
    assert result["backfilled"] == 2
    assert result["skipped"] == 2


@pytest.mark.unit
def test_daily_budget_counts_todays_creates_only():
    url = "https://github.com/acme/one/pull/1"
    memory.remember_pr(repo="acme/one", pr_url=url)
    assert memory.prs_created_today() >= 1
    assert memory.daily_budget_exhausted(10) is False
    assert memory.daily_budget_exhausted(1) is True


@pytest.mark.unit
def test_daily_budget_ignores_old_creates():
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    path = memory.memory_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({
            "repo": "acme/old", "status": "created",
            "pr_url": "https://github.com/acme/old/pull/1", "recorded_at": old,
        }) + "\n",
        encoding="utf-8",
    )
    assert memory.prs_created_today() == 0
    assert memory.daily_budget_exhausted(1) is False
