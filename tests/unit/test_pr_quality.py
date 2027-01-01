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


@pytest.fixture(autouse=True)
def _offline_writable_check(monkeypatch):
    """不连 GitHub 判 push 权限：整条判定退回 opt-in 判据，与 2027-01-01 的旧版一致。

    不关掉的话 ``repo_gate`` 用例会真的打 ``/user/repos`` 翻几十页（实测单条 80 秒）。
    """
    from src.web3_typo_hunter.core import contributable_repos

    monkeypatch.setenv(contributable_repos.ENV_DISABLE, "1")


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
    assert item["rank_reasons"]["stars"] == 854
    assert item["rank_reasons"]["estimated_typos"] == 7
    assert item["rank_reasons"]["clean_files"] == 5
    assert item["rank_reasons"]["owner_open_pr"] is False
    # 未传战绩时排序理由里也必须写清“无战绩”，否则账本看不出分数为何变化
    assert item["rank_reasons"]["merged"] == 0
    assert item["rank_reasons"]["rejected"] == 0
    assert item["rank_reasons"]["history_factor"] == pytest.approx(1.0)


# ------------------------------------------------------------------------ #
# T11：排序接入仓级历史战绩（被更多人合并过的仓优先，被拒过的仓降权）
# ------------------------------------------------------------------------ #
@pytest.mark.unit
def test_rank_typo_candidates_is_unchanged_when_no_history_is_supplied():
    """不传战绩时行为与今天完全一致：分数、顺序、理由都不变。"""
    candidates = [_cand("small/repo", 120, 3), _cand("big/repo", 4000, 3)]
    before = rank_typo_candidates(candidates)
    after = rank_typo_candidates(candidates, outcomes={})
    assert [c["repo"] for c in after] == [c["repo"] for c in before]
    assert [c["rank_score"] for c in after] == [c["rank_score"] for c in before]
    assert all(c["rank_reasons"]["history_factor"] == 1.0 for c in after)
    assert all(c["rank_reasons"]["merged"] == 0 and c["rank_reasons"]["rejected"] == 0
               for c in after)


@pytest.mark.unit
def test_rank_typo_candidates_promotes_repos_that_have_been_merged_before():
    """同星标同处数时，被合并过的仓排到没战绩的仓前面，理由里写明战绩。"""
    ranked = rank_typo_candidates(
        [_cand("fresh/repo", 900, 3), _cand("proven/repo", 900, 3)],
        outcomes={"proven/repo": {"merged": 2, "rejected": 0}},
    )
    assert [c["repo"] for c in ranked] == ["proven/repo", "fresh/repo"]
    top = ranked[0]["rank_reasons"]
    assert top["merged"] == 2 and top["rejected"] == 0
    assert top["history_factor"] > 1.0
    assert ranked[1]["rank_reasons"]["history_factor"] == pytest.approx(1.0)


@pytest.mark.unit
def test_rank_typo_candidates_demotes_repos_that_only_ever_got_rejected():
    """只要被拒过、从没被合并过，就整仓排到“没被拒过”的仓之后，且分数被降权。"""
    ranked = rank_typo_candidates(
        [
            _cand("burned/repo", 800, 3),
            _cand("neutral/repo", 800, 3),
            _cand("proven/repo", 800, 3),
        ],
        outcomes={
            "burned/repo": {"merged": 0, "rejected": 3},
            "proven/repo": {"merged": 1, "rejected": 0},
        },
    )
    assert [c["repo"] for c in ranked] == ["proven/repo", "neutral/repo", "burned/repo"]
    burned = ranked[2]
    assert burned["rank_reasons"]["history_factor"] < 1.0
    # 无被拒战绩的仓不被降权（哪怕没有任何合并）
    assert ranked[1]["rank_reasons"]["history_factor"] == pytest.approx(1.0)
    # 降权是按分数乘的，不是凭空改顺序：同仓无战绩时分数更高
    same_repo_without_history = rank_typo_candidates([_cand("burned/repo", 800, 3)], outcomes={})[0]
    assert burned["rank_score"] == pytest.approx(
        same_repo_without_history["rank_score"] * burned["rank_reasons"]["history_factor"], rel=1e-3
    )
    # 但幅度刻意保守：5000 星被拒过的仓仍排在 200 星无战绩仓前面——
    # 战绩只做“同档内”的先后，不该让排序变成“只有被合并过的仓”。
    wide = rank_typo_candidates(
        [_cand("neutral/repo", 200, 3), _cand("burned/repo", 5000, 9)],
        outcomes={"burned/repo": {"merged": 0, "rejected": 3}},
    )
    assert [c["repo"] for c in wide] == ["burned/repo", "neutral/repo"]


@pytest.mark.unit
def test_rank_typo_candidates_keeps_ties_stable_and_inputs_untouched_with_history():
    """同分同战绩时保持传入顺序；带战绩也不得修改入参。"""
    original = [_cand("b/repo", 700, 4), _cand("a/repo", 700, 4)]
    snapshot = [dict(item) for item in original]
    ranked = rank_typo_candidates(original, outcomes={"a/repo": {"merged": 0, "rejected": 0}})
    assert [c["repo"] for c in ranked] == ["b/repo", "a/repo"]
    assert original == snapshot


@pytest.mark.unit
def test_rank_typo_candidates_survives_broken_history(monkeypatch):
    """战绩账本读挂了不能影响排序：按无战绩处理，绝不抛。"""
    def _boom():
        raise OSError("ledger unreadable")

    monkeypatch.setattr(pr_memory, "outcome_by_repo", _boom)
    ranked = rank_typo_candidates([_cand("acme/widget", 900, 3)], auto_history=True)
    assert ranked[0]["rank_reasons"]["history_factor"] == pytest.approx(1.0)


@pytest.mark.unit
def test_outcome_by_repo_counts_merged_and_rejected_per_repo(tmp_path, monkeypatch):
    """战绩汇总：同仓多次合并/被拒各算各的，被拉黑按被拒计。"""
    ledger = tmp_path / "pr_memory.jsonl"
    ledger.write_text(
        "\n".join(
            [
                '{"repo": "acme/a", "status": "merged"}',
                '{"repo": "acme/a", "status": "merged"}',
                '{"repo": "acme/a", "status": "created"}',
                '{"repo": "acme/b", "status": "rejected"}',
                '{"repo": "acme/b", "status": "blocked"}',
                '{"repo": "acme/c", "status": "open"}',
                "not json at all",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(pr_memory, "memory_path", lambda: ledger)
    monkeypatch.setattr(pr_memory, "_legacy_ledger_path", lambda: tmp_path / "none.jsonl")
    outcomes = pr_memory.outcome_by_repo()
    assert outcomes["acme/a"] == {"merged": 2, "rejected": 0, "pending": 1}
    assert outcomes["acme/b"] == {"merged": 0, "rejected": 2, "pending": 0}
    assert outcomes["acme/c"] == {"merged": 0, "rejected": 0, "pending": 1}
