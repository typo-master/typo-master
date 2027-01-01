"""
PR 质量闸门：改动太小 / 可疑目标 / 低星仓库 / 模板文案 必须被拦下。
"""

import pytest

import src.web3_typo_hunter.core.pr_history as pr_history
from src.web3_typo_hunter.core import pr_memory
from src.web3_typo_hunter.core import pr_quality
from src.web3_typo_hunter.core.pr_quality import (
    BLOCKED_BY_MAINTAINER,
    CLEAN_FILE_BONUS,
    HIGH_VALUE_ALT_STARS,
    LOW_VALUE_REPO,
    RECENTLY_REJECTED,
    SUSPICIOUS_TARGET,
    TEMPLATED_COPY,
    TOO_MANY_PENDING,
    TOO_SMALL,
    check_candidate,
    check_copy_template,
    check_file_diff,
    rank_typo_candidates,
    value_score,
)


@pytest.fixture(autouse=True)
def _fixed_thresholds(monkeypatch):
    """固定阈值为 3 typo / 100 星，测试不依赖 config.yml。"""
    monkeypatch.setattr(
        pr_quality, "_load_pr_thresholds",
        lambda: {"min_typos_for_pr": 3, "min_stars_for_pr": 100},
    )


@pytest.fixture(autouse=True)
def _isolated_memory(tmp_path, monkeypatch):
    """记忆账本重定向到临时目录，避免本机 data/pr_memory.jsonl 让 gate 判定随机化。"""
    monkeypatch.setattr(pr_history, "LEDGER_PATH", tmp_path / "autopilot_pr_history.jsonl")
    monkeypatch.setattr(pr_history, "DOC_PATH", tmp_path / "saved-pr-history.md")


def _verdict(**kwargs):
    defaults = dict(kind="typo", repo="acme/widget", path="README.md",
                    typos_fixed=5, files_changed=1, changed_lines=5, stars=500,
                    title="Fix some typos", body="Corrects a few spelling mistakes.",
                    # 阈值用例只关心改动本身；仓库范围另有一组用例覆盖。
                    contribution_login="acme")
    defaults.update(kwargs)
    return check_candidate(**defaults)


@pytest.mark.unit
def test_good_pr_passes():
    assert _verdict().ok is True


@pytest.mark.unit
def test_single_typo_is_too_small():
    v = _verdict(typos_fixed=1)
    assert v.ok is False
    assert v.code == TOO_SMALL
    assert any("at least 3" in r for r in v.reasons)


@pytest.mark.unit
def test_low_star_repo_is_rejected():
    v = _verdict(stars=50)
    assert v.ok is False
    assert v.code == LOW_VALUE_REPO


@pytest.mark.unit
def test_version_marker_file_is_suspicious():
    v = _verdict(path="VERSION")
    assert v.ok is False
    assert v.code == SUSPICIOUS_TARGET


@pytest.mark.unit
def test_dotfile_target_is_suspicious():
    v = _verdict(path=".gitignore")
    assert v.ok is False
    assert v.code == SUSPICIOUS_TARGET


@pytest.mark.unit
def test_templated_copy_is_rejected():
    v = _verdict(body="🤖 Generated with Claude Code")
    assert v.ok is False
    assert v.code == TEMPLATED_COPY


@pytest.mark.unit
def test_chinese_well_wishes_are_rejected():
    v = _verdict(body="修复完成，祝项目越来越好！")
    assert v.ok is False
    assert v.code == TEMPLATED_COPY


@pytest.mark.unit
def test_too_many_changed_lines_is_rejected():
    v = _verdict(changed_lines=120)
    assert v.ok is False
    assert v.code == TOO_SMALL


@pytest.mark.unit
def test_no_files_changed_is_rejected():
    v = _verdict(files_changed=0)
    assert v.ok is False


@pytest.mark.unit
def test_check_file_diff_flags_url_line():
    before = "See https://example.com/a\n"
    after = "See https://example.com/b\n"
    diff = check_file_diff(before, after)
    assert diff["changed_lines"] == 1
    assert diff["suspicious"]
    assert diff["ok"] is False


@pytest.mark.unit
def test_check_file_diff_counts_changed_lines():
    before = "a\nb\nc\n"
    after = "a\nb2\nc2\n"
    diff = check_file_diff(before, after)
    assert diff["changed_lines"] == 2
    assert diff["ok"] is True


@pytest.mark.unit
def test_check_copy_template_returns_marker():
    assert check_copy_template("Fix typo", "Co-Authored-By: Claude") == "co-authored-by: claude"
    assert check_copy_template("Docs fix", "small correction") is None


@pytest.mark.unit
def test_repo_gate_blocks_blacklisted_repo():
    pr_memory.remember_rejection("acme/widget", "user is blocked", status="blocked")
    v = _verdict(repo_gate=True)
    assert v.ok is False
    # 永久拉黑 ≠ 被关一次的冷却期：前者要能让人看出「是维护者明确要求停止」。
    assert v.code == BLOCKED_BY_MAINTAINER
    assert any("blacklisted" in r for r in v.reasons)


@pytest.mark.unit
def test_repo_gate_blocks_quiet_period_after_rejection():
    url = "https://github.com/acme/widget/pull/9"
    pr_memory.remember_pr(repo="acme/widget", pr_url=url)
    pr_memory.remember_pr_state("acme/widget", url, state="closed", merged=False,
                                reason="maintainer closed this pull request without merging")
    v = _verdict(repo_gate=True)
    assert v.ok is False
    assert v.code == RECENTLY_REJECTED
    assert any("quiet until" in r for r in v.reasons)


@pytest.mark.unit
def test_repo_gate_blocks_when_too_many_prs_pending():
    for i in range(pr_memory.MAX_PENDING_PRS_PER_REPO):
        pr_memory.remember_pr(repo="acme/widget",
                              pr_url=f"https://github.com/acme/widget/pull/{i + 1}")
    v = _verdict(repo_gate=True)
    assert v.ok is False
    assert v.code == TOO_MANY_PENDING
    assert any("awaiting review" in r for r in v.reasons)


@pytest.mark.unit
def test_repo_gate_off_ignores_repo_memory():
    """默认 repo_gate=False 时，记忆库的拦截不影响“这次改动值不值得提”。"""
    pr_memory.remember_rejection("acme/widget", "user is blocked", status="blocked")
    assert _verdict().ok is True


@pytest.mark.unit
def test_value_score_is_monotonic_across_representative_samples():
    empty = value_score(typos_fixed=0, files_changed=0, stars=None, changed_lines=0)
    small = value_score(typos_fixed=3, files_changed=1, stars=100, changed_lines=3)
    big = value_score(typos_fixed=7, files_changed=5, stars=854, changed_lines=7)

    assert empty["value_score"] == 0 and empty["value_grade"] == "D"
    assert small["value_score"] == 24 + 6 + 8 + 12  # 50 → C
    assert small["value_grade"] == "C"
    assert big["value_score"] == 40 + 24 + 16 + 8  # 88 → A
    assert big["value_grade"] == "A"
    assert empty["value_score"] < small["value_score"] < big["value_score"]


@pytest.mark.unit
def test_value_score_is_exposed_in_candidate_metrics():
    v = _verdict(typos_fixed=7, files_changed=5, stars=854, changed_lines=7)
    assert v.metrics["value_score"] == 88
    assert v.metrics["value_grade"] == "A"


@pytest.mark.unit
def test_two_typos_at_high_star_repo_pass_via_alternative_channel():
    v = _verdict(typos_fixed=2, files_changed=1, stars=HIGH_VALUE_ALT_STARS)
    assert v.ok is True
    assert v.code == ""


@pytest.mark.unit
def test_two_typos_below_high_star_bar_stay_too_small():
    stars_below_bar = HIGH_VALUE_ALT_STARS - 1
    v = _verdict(typos_fixed=2, files_changed=1, stars=stars_below_bar)
    assert v.ok is False
    assert v.code == TOO_SMALL


@pytest.mark.unit
def test_single_typo_never_passes_even_at_huge_stars():
    """替代通道只放宽到 2 处；1 处（历史垃圾 PR 的形态）任何星标都不过。"""
    v = _verdict(typos_fixed=1, files_changed=1, stars=50000)
    assert v.ok is False
    assert v.code == TOO_SMALL


def _cand(repo, stars, typos, clean=None, open_pr=False):
    return {
        "repo": repo,
        "stars": stars,
        "estimated_typos": typos,
        "clean_files": typos if clean is None else clean,
        "owner_open_pr": open_pr,
    }


@pytest.mark.unit
def test_rank_typo_candidates_orders_by_stars_when_volume_is_equal():
    """星标是主导项：同样 3 处、同样干净度，星标高的必须排前面。"""
    ranked = rank_typo_candidates([
        _cand("small/repo", 120, 3),
        _cand("big/repo", 4000, 3),
        _cand("mid/repo", 900, 3),
    ])
    assert [c["repo"] for c in ranked] == ["big/repo", "mid/repo", "small/repo"]
    assert ranked[0]["rank_score"] > ranked[1]["rank_score"] > ranked[2]["rank_score"]


@pytest.mark.unit
def test_rank_typo_candidates_volume_breaks_ties_between_equal_stars():
    """星标相同（1+stars 相同 → 星标分相同）时，可修处数多的排前面。"""
    ranked = rank_typo_candidates([
        _cand("few/repo", 800, 3),
        _cand("many/repo", 800, 9),
    ])
    assert [c["repo"] for c in ranked] == ["many/repo", "few/repo"]
    assert ranked[0]["rank_score"] - ranked[1]["rank_score"] == 8 * (9 - 3)


@pytest.mark.unit
def test_rank_typo_candidates_rewards_more_clean_files():
    """查重干净度按文件算：同样的处数，分布在更多干净文件里更值得提（每文件 +8，封顶 3 个）。"""
    ranked = rank_typo_candidates([
        _cand("one_file/repo", 800, 3, clean=1),
        _cand("three_files/repo", 800, 3, clean=3),
        _cand("six_files/repo", 800, 3, clean=6),
    ])
    assert [c["repo"] for c in ranked] == ["three_files/repo", "six_files/repo", "one_file/repo"]
    # 封顶 3 个文件：3 个与 6 个同分，避免文件数无限放大
    assert ranked[0]["rank_score"] == ranked[1]["rank_score"]
    assert ranked[0]["rank_score"] - ranked[2]["rank_score"] == CLEAN_FILE_BONUS * 2


@pytest.mark.unit
def test_rank_typo_candidates_sinks_repo_with_our_open_pr():
    """本账号已有开放 PR 的仓即便星标和处数都更高，也要压到后面（-100 且优先垫底），
    免得编排层把「已经提过」的仓当候选重提。"""
    ranked = rank_typo_candidates([
        _cand("ours_open/pr", 5000, 9, open_pr=True),
        _cand("free/repo", 50, 3),
    ])
    assert [c["repo"] for c in ranked] == ["free/repo", "ours_open/pr"]
    assert ranked[1]["rank_reasons"]["owner_open_pr"] is True
    # 排序层直接按「已有开放 PR」优先垫底；分数层再额外 -100（与不标记时对比）
    same_repo_without_flag = rank_typo_candidates([_cand("ours_open/pr", 5000, 9)])[0]
    assert ranked[1]["rank_score"] == pytest.approx(same_repo_without_flag["rank_score"] - 100)


@pytest.mark.unit
def test_rank_typo_candidates_does_not_mutate_input_and_carries_value_score():
    original = [_cand("acme/widget", 854, 7, clean=5)]
    snapshot = [dict(original[0])]
    ranked = rank_typo_candidates(original)
    assert original[0] == snapshot[0]
    item = ranked[0]
    assert item["repo"] == "acme/widget"
    assert item["value_score"] == 88 and item["value_grade"] == "A"
    assert item["rank_reasons"] == {
        "stars": 854, "estimated_typos": 7, "clean_files": 5, "owner_open_pr": False,
    }
