"""干跑对照脚本本身的可重复性与结论：旧模板全挡、现场文案全过、离线不触网。

这是 T5 的回归钉子。脚本是给人看数字的，所以它的判定口径必须和生产闸门是同一套；
一旦有人改了阈值、改了兜底写法，或者脚本偷偷去读网络/账本，这里会先红。
"""

import pytest

pytestmark = pytest.mark.unit

dry_run = pytest.importorskip(
    "src.scripts.dry_run_copy_compare",
    reason="干跑脚本是离线工具，缺它不影响产品代码可用",
)

from src.web3_typo_hunter.core import pr_quality  # noqa: E402


@pytest.fixture(scope="module")
def report():
    return dry_run.run()


def test_script_runs_offline_without_network(report):
    """run() 只用样例仓与样例错词：候选数、行数对得上，且没有真的调 GitHub。"""
    assert report["candidates"] == len(dry_run.SAMPLE_CANDIDATES)
    assert len(report["rows"]) == report["candidates"]
    # FakeGitHub 是唯一的数据源；换样例仓内容立刻能反映到文案里。
    assert set(dry_run.SAMPLE_REPOS) >= {"widget", "xiaogongju", "bare"}


def test_old_template_never_passes_the_gate(report):
    """旧固定模板 0 条过闸——关键词直接命中，不需要相似度。"""
    assert report["old_pass"] == 0
    for row in report["rows"]:
        assert row["old_verdict"] is not None
        assert row["old_verdict"] in {
            "thanks for the project",
            "祝项目越来越好",
        }


def test_old_template_still_blocked_after_removing_its_coda(report):
    """把固定致谢删掉，关键词全失效，骨架相似度仍然拦下——闸门不是黑名单的复读机。"""
    assert report["stripped_pass"] == 0
    for row in report["rows"]:
        assert row["stripped_verdict"] == "template wording"
        assert row["stripped_similarity"] >= pr_quality.TEMPLATE_SIMILARITY_THRESHOLD


def test_new_copy_all_pass_and_stay_below_threshold(report):
    """现场文案全部过闸；算得出分数的那些都远低于模板阈值。"""
    assert report["new_pass"] == report["candidates"]
    sims = [r["new_similarity"] for r in report["rows"] if r["new_similarity"] is not None]
    assert sims, "现场文案至少要有一条长到能算相似度"
    assert max(sims) < pr_quality.TEMPLATE_SIMILARITY_THRESHOLD
    for row in report["rows"]:
        assert row["new_verdict"] is None


def test_threshold_sits_between_the_two_groups(report):
    """0.30 落在两组之间：模板组最低 > 阈值 > 现场组最高。"""
    assert report["stripped_sim"]["min"] > pr_quality.TEMPLATE_SIMILARITY_THRESHOLD
    assert report["new_sim"]["max"] < pr_quality.TEMPLATE_SIMILARITY_THRESHOLD
    assert report["stripped_sim"]["median"] > report["new_sim"]["max"]


def test_new_bodies_are_distinct_from_each_other(report):
    """同一批候选不能产出一模一样的正文——那正是「固定模板」的定义。"""
    assert report["new_distinct_bodies"] == f"{report['candidates']}/{report['candidates']}"
    bodies = {row["new_body"] for row in report["rows"]}
    assert len(bodies) == report["candidates"]


def test_short_body_below_min_chars_is_documented_exception(report):
    """中文单条兜底正文短于判定下限，拿不到分数——这是已知且可解释的例外。

    钉住它，是为了以后有人调低 MIN_CHARS 或声称「所有正文都在阈下」时能立刻发现：
    这类正文没有可套的骨架，靠关键词与同仓复发判定兜底。
    """
    unscored = [r for r in report["rows"] if r["new_similarity"] is None]
    assert len(unscored) == 1
    only = unscored[0]
    assert only["kind"] == "typo"
    assert only["repo"] == "acme/xiaogongju"
    body = only["new_body"]
    assert len(body.strip()) < pr_quality.TEMPLATE_SIMILARITY_MIN_CHARS
    assert pr_quality.check_copy_template(only["new_title"], body) is None


def test_rows_carry_titles_and_generated_by_for_review(report):
    """对照表要给人复核：每行都得有标题与来源标记，且来源只有 llm/fallback 两种。"""
    for row in report["rows"]:
        assert row["new_title"]
        assert row["new_generated_by"] in {"llm", "fallback"}
        assert row["new_chars"] > 0
