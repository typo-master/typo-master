"""闸门的模板相似度判定：换掉词、句式照搬也得挡，现场写的文案不能误杀。

关键词黑名单只能抓「祝项目越来越好」这类固定串。真正难挡的是一种换皮：
「修复拼写错误 → 修正拼写问题」「祝项目越来越好 → 愿项目越来越好」，
每个句子都换了同义词，但骨架、段落顺序、收尾一句不差。维护者看到的仍然
是同一份模板，所以闸门必须判在骨架层面。
"""

import pytest

import src.web3_typo_hunter.core.pr_history as pr_history
from src.web3_typo_hunter.core import contributable_repos, pr_memory, pr_quality
from src.web3_typo_hunter.core.pr_quality import (
    TEMPLATED_COPY,
    TEMPLATE_SIMILARITY_THRESHOLD,
    check_candidate,
    check_copy_template,
    copy_similarity,
    template_similarity,
)

# 旧产品实际提交过的固定正文（2026-10 goto 2027-01，审计里 46 条都是这个骨架）。
LEGACY_TEMPLATE = """## 修复拼写错误

这个PR修复了文档和代码注释中的一些拼写错误，提高了代码的可读性。

### 修复内容
- `docs/API.md`
- `README.md`

没有功能上的改动，只是文本修正。

祝项目越来越好！"""

# 同一个骨架、逐句换同义词：关键词黑名单完全抓不到。
REWORDED_TEMPLATE = """## 修复拼写问题

本 PR 修正了文档与注释里的若干拼写错误，使代码更易读。

### 修改文件
- `docs/API.md`
- `README.md`

没有功能改动，仅是文字修正。

愿项目越来越好！"""

# 真正按改动现场写的正文：具体行、具体错词、具体原因。
SITE_WRITTEN_ZH = """`docs/API.md` 第 42 行把 `recieve` 拼错了，同段下游示例都用 `receive`，
客户端会收到 200 响应，正文却写着错的词。已按同一节的用法统一成 `receive`，
并把相邻两行的 `seperate` 一并改成 `separate`。

只改这两处文字，接口行为不变。"""

SITE_WRITTEN_EN = """`docs/API.md` says the client will `recieve` a 200 response; corrected to
`receive` so it matches the handler names in `src/server.py`. Also fixed
`seperate` -> `separate` two lines below.

Docs prose only, no behaviour change."""


@pytest.fixture(autouse=True)
def _offline_writable_check(monkeypatch):
    from src.web3_typo_hunter.core import contributable_repos as _cr

    monkeypatch.setenv(_cr.ENV_DISABLE, "1")


@pytest.fixture(autouse=True)
def _fixed_thresholds(monkeypatch):
    monkeypatch.setattr(
        pr_quality, "_load_pr_thresholds",
        lambda: {"min_typos_for_pr": 3, "min_stars_for_pr": 100},
    )


@pytest.fixture(autouse=True)
def _isolated_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(pr_history, "LEDGER_PATH", tmp_path / "autopilot_pr_history.jsonl")
    monkeypatch.setattr(pr_history, "DOC_PATH", tmp_path / "saved-pr-history.md")


def _verdict(**kwargs):
    defaults = dict(kind="typo", repo="acme/widget", path="README.md",
                    typos_fixed=5, files_changed=1, changed_lines=5, stars=500,
                    title="Fix typos in docs", body=SITE_WRITTEN_EN,
                    contribution_login="acme")
    defaults.update(kwargs)
    return check_candidate(**defaults)


@pytest.mark.unit
def test_reworded_template_is_measured_as_similar():
    """同一骨架换同义词，相似度必须落在阈值之上（校准实测 0.43）。"""
    score = copy_similarity(REWORDED_TEMPLATE, LEGACY_TEMPLATE)
    assert score >= TEMPLATE_SIMILARITY_THRESHOLD, score


@pytest.mark.unit
def test_site_written_copy_stays_far_below_the_threshold():
    """按现场写的正文与模板没有共同说法（校准实测 0.00~0.12）。"""
    assert copy_similarity(SITE_WRITTEN_ZH, LEGACY_TEMPLATE) < 0.15
    assert copy_similarity(SITE_WRITTEN_EN, LEGACY_TEMPLATE) < 0.05


@pytest.mark.unit
def test_reworded_template_is_rejected_by_the_gate():
    v = _verdict(title="修复拼写问题", body=REWORDED_TEMPLATE)
    assert v.ok is False
    assert v.code == TEMPLATED_COPY
    assert any("template wording" in r for r in v.reasons)


@pytest.mark.unit
def test_gate_keeps_the_similarity_number_and_comparison_sample():
    """判定要能复盘：留下相似度数值与最像的那份样本开头。"""
    v = _verdict(title="修复拼写问题", body=REWORDED_TEMPLATE)
    assert v.metrics["template_similarity"] >= TEMPLATE_SIMILARITY_THRESHOLD
    assert "修复拼写错误" in v.metrics["template_similarity_sample"]


@pytest.mark.unit
def test_site_written_copy_passes_the_gate():
    v = _verdict(body=SITE_WRITTEN_ZH)
    assert v.ok is True
    assert v.metrics["template_similarity"] < TEMPLATE_SIMILARITY_THRESHOLD


@pytest.mark.unit
def test_keyword_check_also_reports_template_wording():
    """``check_copy_template`` 给其他入口用，理应和闸门同一口径。"""
    assert check_copy_template("修复拼写问题", REWORDED_TEMPLATE) == "template wording"
    assert check_copy_template("Fix typos", SITE_WRITTEN_EN) is None


@pytest.mark.unit
def test_short_bodies_are_not_judged_for_similarity():
    """一两条改动清单天然和什么都像，太短的正文不做相似度判定。"""
    assert template_similarity("- `docs/API.md`") is None
    assert template_similarity("") is None


@pytest.mark.unit
def test_repeating_this_repo_s_own_past_body_is_blocked():
    """模板池之外的复发：同一仓库上次也是这套说法，同样要挡。"""
    unique_but_repeated = (
        "Quick housekeeping: the API guide referred to the client as the "
        '"caller" in six places; renamed them all to "client" so the guide '
        "matches the vocabulary used in the SDK reference. Purely editorial."
    )
    pr_memory.remember_pr(
        repo="acme/widget",
        pr_url="https://github.com/acme/widget/pull/7",
        title="Align terminology in API guide",
        body=unique_but_repeated,
    )
    # 只换了一个数字，骨架与上一条完全一致。
    again = unique_but_repeated.replace("six places", "seven places")
    v = _verdict(
        repo="acme/widget",
        title="Align terminology in API guide",
        body=again,
    )
    assert v.ok is False
    assert v.code == TEMPLATED_COPY


@pytest.mark.unit
def test_a_new_body_in_the_same_repo_is_not_punished():
    """同一仓库换了说法就该放行：闸门挡的是骨架重复，不是「又来一次」。"""
    pr_memory.remember_pr(
        repo="acme/widget",
        pr_url="https://github.com/acme/widget/pull/8",
        title="Align terminology in API guide",
        body=(
            "Quick housekeeping: the API guide referred to the client as the "
            '"caller" in six places; renamed them all to "client".'
        ),
    )
    v = _verdict(repo="acme/widget", body=SITE_WRITTEN_ZH)
    assert v.ok is True


@pytest.mark.unit
def test_our_own_fallback_copy_does_not_trip_the_repeat_check():
    """回归：自己的兜底正文句式很短很稳，不能被「本仓复发」判成复制品。

    2027-01-02 第一次把历史正文直接并进模板池时，两条只差文件名列表的兜底
    正文相似度打到 1.00，正常候选被挡（test_autopilot 里两条用例红了）。
    模板池（骨架是不是旧模板，0.30）与「本仓复发」（是不是复制品，0.75）
    必须分开判、用不同阈值 —— 同模板 rebuild 的兜底正文恰好落在两者之间。
    """
    from src.web3_typo_hunter.core.pr_writer import PRContentWriter

    class _NoGitHub:
        pass

    writer = PRContentWriter(_NoGitHub(), None)
    first = writer.generate(owner="acme", repo="docs", path="README.md",
                            kind="typo_batch", files=["README.md"],
                            details="- `recieve` -> `receive` in `README.md`")
    pr_memory.remember_pr(
        repo="acme/docs",
        pr_url="https://github.com/acme/docs/pull/3",
        title=first.title,
        body=first.body,
        content_source=first.generated_by,
    )
    # 同仓第二条：错词不同、条数不同，但继承同一句式（相似度 ~0.50）。
    second_content = writer.generate(
        owner="acme", repo="docs", path="README.md", kind="typo_batch",
        files=["README.md"],
        details="- `seperate` -> `separate` in `README.md`\n"
                "- `occured` -> `occurred` in `README.md`",
    )
    second = check_candidate(
        kind="typo_batch", repo="acme/docs", path="README.md", typos_fixed=3,
        files_changed=1, changed_lines=3, stars=5000,
        title=second_content.title, body=second_content.body,
    )
    assert second.ok is True, second.reasons
    assert second.metrics["repeat_body_similarity"] < 0.75
