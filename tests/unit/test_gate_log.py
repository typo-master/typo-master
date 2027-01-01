"""出闸记录（gate_log）：每次提交尝试都留痕，过闸与被挡都算。

指标「过闸候选率」的分母是**所有提交尝试**，不是"提交成功的那几个"。
197 行 ``check_pr`` 干跑看不出过闸率，因为被挡的候选一条都没记。
"""

import json
from pathlib import Path

import pytest

from src.web3_typo_hunter.core import pr_quality
from src.web3_typo_hunter.core import pr_history


@pytest.fixture(autouse=True)
def _isolated_ledgers(tmp_path, monkeypatch):
    """账本一律重定向到 tmp，绝不碰仓库里的 data/。"""
    monkeypatch.setattr(pr_history, "LEDGER_PATH", tmp_path / "autopilot_pr_history.jsonl")
    monkeypatch.setattr(pr_quality, "GATE_LOG_PATH", tmp_path / "gate_log.jsonl")
    monkeypatch.setattr(pr_quality, "GATE_LOG_ENABLED", True)
    return tmp_path


def _rows(tmp_path):
    path = tmp_path / "gate_log.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_passed_candidate_is_recorded():
    verdict = pr_quality.check_candidate(
        kind="typo_batch", repo="someone/big-repo", path="README.md",
        typos_fixed=5, files_changed=2, changed_lines=5, stars=900,
        title="Fix a few typos in README", body="These words were misspelled.",
    )
    assert verdict.ok, verdict.reasons
    rows = [r for r in _rows(pr_quality.GATE_LOG_PATH.parent) if r["repo"] == "someone/big-repo"]
    assert len(rows) == 1
    row = rows[0]
    assert row["ok"] is True
    assert row["code"] == ""
    assert row["kind"] == "typo_batch"
    assert row["path"] == "README.md"
    assert row["metrics"]["typos_fixed"] == 5
    assert row["at"].endswith("+00:00")


def test_blocked_candidate_is_recorded_with_its_code():
    verdict = pr_quality.check_candidate(
        kind="typo", repo="someone/tiny-repo", path="README.md",
        typos_fixed=1, files_changed=1, changed_lines=1, stars=3,
        title="Fix a typo", body="One word.",
    )
    assert not verdict.ok
    assert verdict.code in {pr_quality.TOO_SMALL, pr_quality.LOW_VALUE_REPO}
    rows = [r for r in _rows(pr_quality.GATE_LOG_PATH.parent) if r["repo"] == "someone/tiny-repo"]
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert rows[0]["code"] == verdict.code
    assert rows[0]["reasons"]


def test_repo_gate_rejection_is_recorded_with_scoped_code(tmp_path, monkeypatch):
    monkeypatch.setenv("TYPOMASTER_GITHUB_LOGIN", "octocat")
    verdict = pr_quality.check_candidate(
        kind="typo_batch", repo="stranger/huge-repo", path="README.md",
        typos_fixed=9, files_changed=3, changed_lines=9, stars=5000,
        title="Fix several typos in README", body="Updated spelling in README.",
        repo_gate=True,
    )
    assert not verdict.ok
    assert verdict.code == pr_quality.FOREIGN_REPO
    rows = [r for r in _rows(tmp_path) if r["repo"] == "stranger/huge-repo"]
    assert len(rows) == 1
    assert rows[0]["code"] == pr_quality.FOREIGN_REPO


def test_pass_rate_survives_unwritable_log(tmp_path, monkeypatch):
    """日志目录不可写时提交路径照常返回，只是这一行没落盘。"""
    blocked_dir = tmp_path / "nope"
    blocked_dir.mkdir()
    monkeypatch.setattr(pr_quality, "GATE_LOG_PATH", blocked_dir / "sub" / "gate_log.jsonl")
    # 让父目录变成普通文件，mkdir 失败
    (blocked_dir / "sub").write_text("not a directory", encoding="utf-8")
    verdict = pr_quality.check_candidate(
        kind="typo_batch", repo="anyone/any", path="README.md",
        typos_fixed=5, files_changed=1, changed_lines=5, stars=900,
        title="Fix typos in README", body="Corrected spelling.",
    )
    assert verdict.ok
    assert _rows(tmp_path) == []


def test_unserialisable_metric_does_not_break_check(tmp_path, monkeypatch):
    """真正序列化不了的值也必须被兜住：这一行宁可不落盘，也不能抛出去。

    ``_record_gate_outcome`` 用 ``default=str`` 兜不住不支持的键类型与环，所以精确地把
    ``default`` 拿掉再喂一个会炸的对象。
    """
    import src.web3_typo_hunter.core.pr_quality as pq

    real_dumps = json.dumps

    def _strict_dumps(obj, **kwargs):
        kwargs.pop("default", None)
        return real_dumps(obj, **kwargs)

    monkeypatch.setattr(json, "dumps", _strict_dumps)
    pq._write_gate_row({"repo": "x/y", "payload": {1, 2}})  # set 不是 JSON 类型
    monkeypatch.setattr(json, "dumps", real_dumps)
    assert _rows(tmp_path) == []


def test_summary_aggregates_pass_rate_and_codes(tmp_path):
    offenders = [
        dict(kind="typo_batch", repo="a/one", path="README.md", typos_fixed=5,
             files_changed=1, changed_lines=5, stars=900,
             title="Fix typos here", body="Spelling."),
        dict(kind="typo", repo="b/two", path="README.md", typos_fixed=1,
             files_changed=1, changed_lines=1, stars=2,
             title="Fix a typo", body="One word."),
        dict(kind="typo", repo="c/three", path="README.md", typos_fixed=1,
             files_changed=0, changed_lines=0, stars=None,
             title="Fix a typo", body="One word."),
    ]
    for kwargs in offenders:
        pr_quality.check_candidate(**kwargs)
    summary = pr_quality.gate_log_summary()
    assert summary["attempts"] == 3
    assert summary["passed"] == 1
    assert summary["blocked"] == 2
    assert summary["pass_rate"] == pytest.approx(1 / 3, rel=1e-3)
    # 判定码分布要和每个候选自己的 code 对得上，而不是笼统地分成“挡掉了”。
    expected: dict = {}
    for row in _rows(tmp_path):
        if row["ok"]:
            continue
        expected[row["code"]] = expected.get(row["code"], 0) + 1
    assert expected  # 真有被挡的才比较
    assert summary["codes"] == expected
    assert summary["by_repo"] == {"a/one": 1, "b/two": 1, "c/three": 1}


def test_summary_is_none_without_history(tmp_path):
    summary = pr_quality.gate_log_summary(tmp_path / "missing.jsonl")
    assert summary["attempts"] == 0
    assert summary["pass_rate"] is None


def test_summary_skips_corrupt_lines(tmp_path):
    """账本坏行（手工编辑/写一半）不能被当成一次尝试。"""
    path = tmp_path / "gate_log.jsonl"
    path.write_text(
        '{"ok": true, "repo": "a/one", "code": "", "kind": "typo", "path": "", "metrics": {}}\n'
        'not json at all\n\n'
        '{"ok": false, "repo": "b/two", "code": "too_small", "kind": "typo", "path": "", "metrics": {}}\n',
        encoding="utf-8",
    )
    summary = pr_quality.gate_log_summary(path)
    assert summary["attempts"] == 2
    assert summary["passed"] == 1


def test_gate_log_can_be_switched_off(monkeypatch, tmp_path):
    """干跑脚本想静默时能关；默认必须是开的。"""
    monkeypatch.setattr(pr_quality, "GATE_LOG_ENABLED", False)
    pr_quality.check_candidate(
        kind="typo_batch", repo="a/one", path="README.md", typos_fixed=5,
        files_changed=1, changed_lines=5, stars=900,
        title="Fix typos here", body="Spelling.",
    )
    assert _rows(tmp_path) == []


def test_default_gate_log_is_enabled_and_next_to_the_ledger():
    """默认值：账本放在项目根 data/ 下（与 pr_history 同一目录），开关默认开。

    ``GATE_LOG_PATH`` 会被 fixture 重定向，所以查它导入时算好的根目录 ``_GATE_LOG_HOME``。
    """
    home = pr_quality._GATE_LOG_HOME
    assert home.name == "data"
    assert (home.parent / "src" / "web3_typo_hunter").is_dir()
    assert pr_quality.GATE_LOG_ENABLED is True


def _write_rows(path, rows):
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
    )


def test_cli_gate_log_prints_pass_rate_and_codes(tmp_path, monkeypatch, caplog):
    """运维要能一眼看到过闸率与判定码分布，而不是翻 jsonl 自己数。"""
    import asyncio

    from src.scripts.web3_typo_hunter_cli import run_gate_log_command

    log_path = tmp_path / "gate_log.jsonl"
    _write_rows(log_path, [
        {"ok": True, "code": "", "repo": "acme/ok", "kind": "typo", "path": "README.md", "at": "t1"},
        {"ok": False, "code": "too_small", "repo": "acme/small", "kind": "typo", "path": "a.py", "at": "t2"},
        {"ok": False, "code": "foreign_repo", "repo": "other/x", "kind": "typo", "path": "b.py", "at": "t3"},
    ])
    monkeypatch.setattr(pr_quality, "GATE_LOG_PATH", log_path)

    class Args:
        path = None
        json = False

    Args.path = str(log_path)
    with caplog.at_level("INFO"):
        result = asyncio.run(run_gate_log_command(Args()))

    assert result["attempts"] == 3
    assert result["passed"] == 1
    assert result["blocked"] == 2
    assert result["pass_rate"] == pytest.approx(1 / 3, rel=1e-6)
    assert result["codes"] == {"too_small": 1, "foreign_repo": 1}
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "33.3%" in text or "0.333" in text
    assert "too_small" in text and "foreign_repo" in text


def test_cli_gate_log_json_mode_and_missing_log(tmp_path, monkeypatch, caplog):
    """账本不存在时不能崩，给 0 计数 + 未知过闸率；--json 输出可直接管道给别的工具。"""
    import asyncio

    from src.scripts.web3_typo_hunter_cli import run_gate_log_command

    missing = tmp_path / "nope" / "gate_log.jsonl"
    monkeypatch.setattr(pr_quality, "GATE_LOG_PATH", missing)

    class Args:
        path = str(missing)
        json = True

    with caplog.at_level("INFO"):
        result = asyncio.run(run_gate_log_command(Args()))

    assert result == {
        "attempts": 0, "passed": 0, "blocked": 0, "pass_rate": None,
        "codes": {}, "by_repo": {},
    }
    payload = json.loads([r.getMessage() for r in caplog.records][-1])
    assert payload["attempts"] == 0 and payload["pass_rate"] is None
