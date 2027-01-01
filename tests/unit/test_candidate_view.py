"""候选视图：干跑就能看到「接战绩前 vs 接战绩后」的排名变化。

T11 把仓级战绩接进排序后，排序理由写在 ``rank_reasons`` 里、分数变了，
但没有任何面向人的出口能一眼看出「哪个仓升了几位、为什么」。这个视图就是那个出口：
只读、可对比、账本坏了也要能降级输出。
"""

import json

import pytest

from src.web3_typo_hunter.core import pr_memory
from src.web3_typo_hunter.core.candidate_view import build_candidate_view, format_candidate_view
from src.web3_typo_hunter.core.pr_quality import rank_typo_candidates


@pytest.fixture(autouse=True)
def _isolated_ledger(tmp_path, monkeypatch):
    ledger = tmp_path / "pr_memory.jsonl"
    monkeypatch.setattr(pr_memory, "memory_path", lambda: ledger)
    monkeypatch.setattr(pr_memory, "_legacy_ledger_path", lambda: tmp_path / "none.jsonl")
    return ledger


CANDIDATES = [
    {"repo": "acme/won", "stars": 900, "estimated_typos": 3},
    {"repo": "acme/burned", "stars": 900, "estimated_typos": 3},
    {"repo": "acme/fresh", "stars": 900, "estimated_typos": 3},
]


def test_view_reports_new_and_old_rank_and_the_delta():
    """同分候选里，被合并过的仓上升、只被拒过的仓下降，delta 写成可读的数字。"""
    view = build_candidate_view(
        CANDIDATES,
        outcomes={
            "acme/won": {"merged": 2, "rejected": 0},
            "acme/burned": {"merged": 0, "rejected": 3},
        },
    )
    rows = {row["repo"]: row for row in view["candidates"]}
    assert rows["acme/won"]["rank"] == 1
    assert rows["acme/won"]["old_rank"] == 1
    assert rows["acme/won"]["delta"] == 0
    assert rows["acme/won"]["history_factor"] == pytest.approx(1.15)
    assert rows["acme/burned"]["rank"] == 3
    assert rows["acme/burned"]["old_rank"] == 2
    assert rows["acme/burned"]["delta"] == -1
    assert rows["acme/burned"]["history_factor"] == pytest.approx(0.6)
    assert rows["acme/fresh"]["history_factor"] == pytest.approx(1.0)


def test_view_carries_the_fields_a_human_needs():
    """每行都要有 repo / rank_score / 旧分 / history_factor / value_grade，
    否则「为什么升了」没法复核。"""
    view = build_candidate_view(CANDIDATES, outcomes={})
    first = view["candidates"][0]
    for key in ("repo", "rank", "old_rank", "delta", "rank_score", "old_rank_score",
                "history_factor", "value_score", "value_grade", "merged", "rejected"):
        assert key in first, key
    assert view["counts"] == {"candidates": 3, "promoted": 0, "demoted": 0, "unchanged": 3}
    assert [row["rank"] for row in view["candidates"]] == [1, 2, 3]


def test_view_without_history_matches_the_plain_ranking():
    """不传战绩时新排名必须就是旧排名（视图不能自己引入偏差）。"""
    view = build_candidate_view(CANDIDATES)
    plain = rank_typo_candidates(CANDIDATES, outcomes={})
    assert [row["repo"] for row in view["candidates"]] == [c["repo"] for c in plain]


def test_view_degrades_when_ledger_is_missing_or_corrupt(tmp_path, monkeypatch):
    """账本不存在或全是坏行时，视图照常给出「无战绩」的结果，不抛。"""
    ledger = tmp_path / "garbage" / "pr_memory.jsonl"
    ledger.parent.mkdir()
    ledger.write_text("not json\n{\"repo\": \"acme/x\", \"status\": }\n", encoding="utf-8")
    monkeypatch.setattr(pr_memory, "memory_path", lambda: ledger)
    view = build_candidate_view(CANDIDATES)
    assert view["history_repo_count"] == 0
    assert view["counts"]["candidates"] == 3
    assert all(row["history_factor"] == pytest.approx(1.0) for row in view["candidates"])


def test_view_reads_real_ledger_by_default(_isolated_ledger):
    """不传 outcomes 时自动读账本（与 rank_typo_candidates 的默认一致）。"""
    _isolated_ledger.write_text(
        json.dumps({"repo": "acme/won", "status": "merged"}) + "\n"
        + json.dumps({"repo": "acme/burned", "status": "rejected"}) + "\n",
        encoding="utf-8",
    )
    view = build_candidate_view(CANDIDATES)
    rows = {row["repo"]: row for row in view["candidates"]}
    assert rows["acme/won"]["merged"] == 1
    assert rows["acme/burned"]["rejected"] == 1
    assert view["history_repo_count"] == 2


def test_formatter_shows_promotions_and_demotions_without_json():
    """文本输出要点名升/降的仓与位数，运维不用读 JSON。"""
    view = build_candidate_view(
        CANDIDATES,
        outcomes={
            "acme/won": {"merged": 2, "rejected": 0},
            "acme/burned": {"merged": 0, "rejected": 3},
        },
    )
    text = format_candidate_view(view)
    assert "acme/won" in text and "acme/burned" in text
    assert "112" not in text  # 不出现裸内部键名
    assert "升" in text and "降" in text


def test_cli_candidates_prints_view_and_json(monkeypatch, caplog):
    """CLI 两个模式都要能跑：文本给人看，--json 给脚本管道。"""
    import asyncio

    from src.scripts.web3_typo_hunter_cli import run_candidates_command

    monkeypatch.setattr(pr_memory, "outcome_by_repo",
                        lambda: {"acme/burned": {"merged": 0, "rejected": 2, "pending": 0}})

    class Args:
        candidate = ["acme/burned:900:3", "acme/fresh:900:3"]
        json = False

    with caplog.at_level("INFO"):
        view = asyncio.run(run_candidates_command(Args()))
    assert view["counts"]["demoted"] == 1
    text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "acme/burned" in text and "降 1 位" in text

    Args.json = True
    caplog.clear()
    with caplog.at_level("INFO"):
        asyncio.run(run_candidates_command(Args()))
    payload = json.loads([rec.getMessage() for rec in caplog.records][-1])
    assert payload["counts"]["candidates"] == 2


def test_cli_candidates_defaults_to_the_real_sample_ledger(monkeypatch, caplog):
    """不带 --candidate 时用内置真实样本；账本缺战绩也要能出结果。"""
    import asyncio

    from src.scripts.web3_typo_hunter_cli import run_candidates_command

    monkeypatch.setattr(pr_memory, "outcome_by_repo", lambda: {})

    class Args:
        candidate = []
        json = False

    with caplog.at_level("INFO"):
        view = asyncio.run(run_candidates_command(Args()))
    assert view["counts"]["candidates"] == 5
    assert all(row["history_factor"] == pytest.approx(1.0) for row in view["candidates"])
