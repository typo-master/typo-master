"""PR 价值指标：账本聚合、终态收敛、空账本与窗口边界。

这里不查网络、不写真实账本：所有输入都是合成行，读写真实账本的
``summarize`` 用例会把 ``pr_memory.memory_path`` 指到 tmp_path。
"""

from datetime import datetime, timedelta, timezone

import pytest

from src.web3_typo_hunter.core import value_metrics as vm


def _row(status, *, at, repo="acme/widget", path="README.md", typo="recieve",
         comments=0, files_changed=0, kind="typo", pr_url="https://github.com/acme/widget/pull/1",
         reason=None):
    return {
        "repo": repo,
        "status": status,
        "pr_url": pr_url,
        "path": path,
        "typo": typo,
        "kind": kind,
        "comments": comments,
        "files_changed": files_changed,
        "recorded_at": at,
        "reason": reason,
    }


NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)


@pytest.mark.unit
def test_empty_ledger_reports_none_rates_not_zero():
    summary = vm.aggregate([])
    assert summary["prs"] == 0
    assert summary["terminal"] == 0
    # 没有样本时必须给 None，否则「0% 合并率」会被当成「提了但没人要」。
    assert summary["merge_rate"] is None
    assert summary["maintainer_negative_rate"] is None
    assert summary["avg_files_changed"] is None


@pytest.mark.unit
def test_same_pr_rows_collapse_to_one_terminal_status():
    rows = [
        _row("created", at="2026-12-30T10:00:00+00:00", files_changed=3),
        _row("merged", at="2027-01-02T10:00:00+00:00"),
    ]
    summary = vm.aggregate(rows)
    assert summary["prs"] == 1
    assert summary["merged"] == 1
    assert summary["pending"] == 0
    assert summary["merge_rate"] == 1.0
    # 后来的状态行没有 files_changed，不能把体量清零。
    assert summary["avg_files_changed"] == 3.0


@pytest.mark.unit
def test_rejection_with_comment_counts_as_maintainer_negative_feedback():
    rows = [_row("rejected", at="2026-12-30T10:00:00+00:00", comments=2)]
    summary = vm.aggregate(rows)
    assert summary["terminal"] == 1
    assert summary["commented_rejections"] == 1
    assert summary["maintainer_negative_rate"] == 1.0


@pytest.mark.unit
def test_silent_close_is_tracked_separately():
    rows = [
        _row("rejected", at="2026-12-30T10:00:00+00:00", pr_url="https://github.com/a/b/pull/1"),
        _row("merged", at="2026-12-30T10:00:00+00:00", pr_url="https://github.com/a/b/pull/2"),
    ]
    summary = vm.aggregate(rows)
    assert summary["silent_rejections"] == 1
    assert summary["silent_rejection_rate"] == 0.5
    assert summary["merge_rate"] == 0.5


@pytest.mark.unit
def test_blocked_outranks_rejected():
    rows = [
        _row("rejected", at="2026-12-30T10:00:00+00:00", reason="closed without merging"),
        _row("blocked", at="2026-12-31T10:00:00+00:00", reason="user is blocked"),
    ]
    summary = vm.aggregate(rows)
    assert summary["prs"] == 1
    assert summary["blocked"] == 1
    assert summary["rejected"] == 0
    assert summary["blocked_rate"] == 1.0


@pytest.mark.unit
def test_open_pr_is_pending_and_not_in_denominator():
    rows = [
        _row("open", at="2026-12-31T10:00:00+00:00", pr_url="https://github.com/a/b/pull/3"),
        _row("rejected", at="2026-12-30T10:00:00+00:00", pr_url="https://github.com/a/b/pull/4"),
    ]
    summary = vm.aggregate(rows)
    assert summary["pending"] == 1
    assert summary["terminal"] == 1
    # 只有 1 条终结（被拒），所以合并率是 0%，不是 0/2。
    assert summary["merge_rate"] == 0.0


@pytest.mark.unit
def test_days_window_drops_older_rows():
    rows = [
        _row("rejected", at="2026-06-01T10:00:00+00:00", pr_url="https://github.com/a/b/pull/1"),
        _row("merged", at="2026-12-31T10:00:00+00:00", pr_url="https://github.com/a/b/pull/2"),
    ]
    windowed = vm.aggregate(rows, days=90, now=NOW)
    assert windowed["prs"] == 1
    assert windowed["merged"] == 1
    assert windowed["merge_rate"] == 1.0
    full = vm.aggregate(rows, now=NOW)
    assert full["prs"] == 2
    assert full["merge_rate"] == 0.5


@pytest.mark.unit
def test_by_kind_and_by_month_grouping():
    rows = [
        _row("merged", at="2026-11-10T10:00:00+00:00", pr_url="https://github.com/a/b/pull/1"),
        _row("rejected", at="2026-11-20T10:00:00+00:00", pr_url="https://github.com/a/b/pull/2"),
        _row("merged", at="2026-12-10T10:00:00+00:00", pr_url="https://github.com/c/d/pull/3",
             kind="bug"),
    ]
    summary = vm.aggregate(rows)
    assert summary["by_kind"]["typo"]["prs"] == 2
    assert summary["by_kind"]["typo"]["merge_rate"] == 0.5
    assert summary["by_kind"]["bug"]["merged"] == 1
    assert summary["by_month"]["2026-11"]["prs"] == 2
    assert summary["by_month"]["2026-12"]["merged"] == 1


@pytest.mark.unit
def test_duplicate_pair_is_flagged():
    rows = [
        _row("rejected", at="2026-12-01T10:00:00+00:00", pr_url="https://github.com/a/b/pull/1"),
        _row("rejected", at="2026-12-20T10:00:00+00:00", pr_url="https://github.com/a/b/pull/2"),
    ]
    summary = vm.aggregate(rows)
    assert summary["duplicate_submissions"] == 1


@pytest.mark.unit
def test_rows_without_url_are_not_merged_with_each_other():
    rows = [
        _row("rejected", at="2026-12-01T10:00:00+00:00", pr_url=None, repo="a/b", typo="x"),
        _row("merged", at="2026-12-02T10:00:00+00:00", pr_url=None, repo="c/d", typo="y"),
    ]
    summary = vm.aggregate(rows)
    assert summary["prs"] == 2


@pytest.mark.unit
def test_summarize_reads_redirected_ledger(tmp_path, monkeypatch):
    import src.web3_typo_hunter.core.pr_memory as memory

    ledger = tmp_path / "pr_memory.jsonl"
    ledger.write_text(
        '{"repo": "acme/widget", "status": "merged", "pr_url": '
        '"https://github.com/acme/widget/pull/1", "recorded_at": "2026-12-30T10:00:00+00:00",'
        ' "files_changed": 2, "kind": "typo"}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(memory, "memory_path", lambda: ledger)
    # 旧账本也指到空文件，避免把本机历史混进断言。
    monkeypatch.setattr(memory, "_legacy_ledger_path", lambda: tmp_path / "legacy.jsonl")

    summary = vm.summarize()
    assert summary["prs"] == 1
    assert summary["merged"] == 1
    assert summary["merge_rate"] == 1.0
    assert summary["avg_files_changed"] == 2.0


@pytest.mark.unit
def test_format_report_mentions_denominator_and_no_fake_zero():
    text = vm.format_report(vm.aggregate([]))
    assert "合并率" in text
    assert "—（无已终结样本）" in text
    assert "已终结" in text


@pytest.mark.unit
def test_format_report_shows_real_numbers():
    rows = [_row("merged", at="2026-12-30T10:00:00+00:00"),
            _row("rejected", at="2026-12-31T10:00:00+00:00",
                 pr_url="https://github.com/acme/widget/pull/2")]
    text = vm.format_report(vm.aggregate(rows, days=90, now=NOW))
    assert "最近 90 天" in text
    assert "50.0%" in text
