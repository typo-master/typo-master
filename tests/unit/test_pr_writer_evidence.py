"""兜底文案必须由改动现场的证据拼成，而不是一段对所有仓库通用的话。

历史实现（PRContentWriter._fallback）无论仓库、文件、错词是什么，正文都是
"仅文档修改，不影响功能。" —— 同一仓库连提两条 PR 逐字相同，维护者一眼看出
是批量模板。这里逐 kind 钉住"正文里有本次改动的证据"，并检验同仓连续两条
不会逐字复读。全程 mock，不触网。
"""

from __future__ import annotations

import pytest

import src.web3_typo_hunter.core.pr_history as pr_history
import src.web3_typo_hunter.core.pr_memory as memory
from src.web3_typo_hunter.core.pr_writer import (
    LANGUAGE_EN,
    LANGUAGE_ZH,
    _EN_CODA,
    _ZH_CODA,
    PRContentWriter,
)

EN_README = (
    "# Widget\n\nA small widget library for building dashboards. "
    "Install it with pip and read the documentation for usage examples.\n"
)

ZH_README = (
    "# 小工具\n\n这是一个用于构建仪表盘的小型组件库，安装后即可使用。"
    "文档包含完整的示例和常见问题说明，欢迎提交改进建议。\n"
)

# 旧兜底里对所有仓库复用的收尾句：一条都不应再出现。
GENERIC_CODA = (
    "仅文档修改，不影响功能",
    "Documentation-only change",
    "no functional behavior is affected",
    "祝项目越来越好",
)


class FakeGitHub:
    def __init__(self, readme: str):
        self.readme = readme

    def get_readme(self, owner, repo):
        return self.readme

    def get_contributing_guide(self, owner, repo):
        return None

    def get_pull_request_template(self, owner, repo):
        return None

    def get_repository(self, owner, repo):
        return {}


@pytest.fixture(autouse=True)
def _isolated_memory(tmp_path, monkeypatch):
    """把 PR 记忆账本指向临时目录：兜底文案会读"本仓第几条 PR"。"""
    monkeypatch.setattr(pr_history, "LEDGER_PATH", tmp_path / "autopilot_pr_history.jsonl")
    monkeypatch.setattr(pr_history, "DOC_PATH", tmp_path / "saved-pr-history.md")
    yield tmp_path


def _zh_writer():
    return PRContentWriter(FakeGitHub(ZH_README))


def _en_writer():
    return PRContentWriter(FakeGitHub(EN_README))


def _assert_no_generic_coda(content):
    for marker in GENERIC_CODA:
        assert marker not in content.body, f"兜底正文仍含通用收尾句：{marker}"
        assert marker not in content.title


@pytest.mark.unit
def test_typo_fallback_quotes_the_sentence_it_touches():
    content = _en_writer().generate(
        owner="acme",
        repo="widget",
        path="docs/usage.md",
        wrong="recieve",
        right="receive",
        context="Install the package, then call recieve() to fetch the payload.",
    )
    assert content.generated_by == "fallback"
    assert "docs/usage.md" in content.body
    assert "recieve" in content.body and "receive" in content.body
    assert "call recieve() to fetch the payload" in content.body
    _assert_no_generic_coda(content)


@pytest.mark.unit
def test_chinese_typo_fallback_quotes_the_sentence_it_touches():
    content = _zh_writer().generate(
        owner="acme",
        repo="widget",
        path="docs/usage.md",
        wrong="资迅",
        right="资讯",
        context="更多资迅请看文档目录。",
    )
    assert content.generated_by == "fallback"
    assert "原句" in content.body
    assert "更多资迅请看文档目录" in content.body
    assert "资迅" in content.title
    _assert_no_generic_coda(content)


@pytest.mark.unit
def test_typo_batch_fallback_lists_every_corrected_pair():
    content = _en_writer().generate(
        owner="acme",
        repo="widget",
        path="README.md",
        kind="typo_batch",
        files=["README.md", "docs/api.md", "docs/cli.md"],
        details="- `recieve` -> `receive` in `README.md`\n- `lenght` -> `length` in `docs/api.md`",
    )
    assert content.generated_by == "fallback"
    assert "`recieve` -> `receive`" in content.body
    assert "`lenght` -> `length`" in content.body
    assert "docs/cli.md" in content.body
    _assert_no_generic_coda(content)


@pytest.mark.unit
def test_issue_fallback_carries_the_issue_and_the_code_it_touches():
    content = _en_writer().generate(
        owner="acme",
        repo="widget",
        path="README.md",
        kind="issue",
        wrong="AGENTS.md",
        right="agents.md",
        issue={"number": 12, "title": "Broken link", "body": "README links to a missing file"},
        context="See AGENTS.md for contributor rules.",
    )
    assert content.generated_by == "fallback"
    assert "agents.md" in content.title
    assert "README.md" in content.body
    assert "See AGENTS.md for contributor rules" in content.body
    _assert_no_generic_coda(content)


@pytest.mark.unit
def test_docs_fallback_is_the_issue_copy_not_a_typo_paragraph():
    """docs 维度与 issue 维度同一语义：说明链接坏了、修成了什么，而不是拼写。"""
    content = _en_writer().generate(
        owner="acme", repo="widget", path="CONTRIBUTING.md", kind="docs",
        right="docs/AGENTS.md",
    )
    assert content.generated_by == "fallback"
    assert "CONTRIBUTING.md" in content.body
    assert "docs/AGENTS.md" in content.body
    assert "typo" not in content.title.lower()
    _assert_no_generic_coda(content)


@pytest.mark.unit
def test_bug_fallback_is_bug_copy_with_the_old_code():
    content = _en_writer().generate(
        owner="acme", repo="widget", path="src/widget.py", kind="bug",
        wrong="except:", right="except Exception:",
        context="    except:\n        pass",
    )
    assert content.generated_by == "fallback"
    assert "Fix `except:` in src/widget.py" in content.title
    assert "except Exception" in content.body
    assert "except:" in content.body
    _assert_no_generic_coda(content)


@pytest.mark.unit
def test_translation_fallback_names_the_language_and_the_new_file():
    content = _en_writer().generate(
        owner="acme", repo="widget", path="README.zh.md", kind="translation", target_lang="zh",
    )
    assert content.generated_by == "fallback"
    assert content.title == "docs: add Chinese translation of README"
    assert "README.zh.md" in content.body
    _assert_no_generic_coda(content)


@pytest.mark.unit
def test_issue_fix_fallback_uses_the_plan_summary_and_files():
    content = _en_writer().generate(
        owner="acme", repo="widget", path="src/widget.py", kind="issue_fix",
        issue={"number": 42, "title": "Crash on empty input"},
        files=["src/widget.py", "tests/test_widget.py"],
        details="Guard against empty input in parse()",
    )
    assert content.generated_by == "fallback"
    assert content.title == "Fix #42: Crash on empty input"
    assert "src/widget.py" in content.body
    assert "tests/test_widget.py" in content.body
    assert "Guard against empty input" in content.body
    _assert_no_generic_coda(content)


@pytest.mark.unit
def test_second_pr_in_the_same_repo_does_not_repeat_the_first_verbatim():
    """同仓第二次兜底必须换措辞：逐字复读是最容易被看出的批量模板特征。"""
    writer = _en_writer()
    first = writer.generate(
        owner="acme", repo="widget", path="docs/a.md", wrong="recieve", right="receive",
    )
    memory.remember_pr(
        repo="acme/widget",
        pr_url="https://github.com/acme/widget/pull/1",
        content_source="fallback",
    )
    second = writer.generate(
        owner="acme", repo="widget", path="docs/a.md", wrong="recieve", right="receive",
    )
    assert first.body != second.body
    assert any(coda in second.body for coda in _EN_CODA)


@pytest.mark.unit
def test_chinese_second_pr_also_switches_its_wording():
    writer = _zh_writer()
    first = writer.generate(
        owner="acme", repo="widget", path="docs/a.md", wrong="资迅", right="资讯",
    )
    for index in (1, 2):
        memory.remember_pr(
            repo="acme/widget",
            pr_url=f"https://github.com/acme/widget/pull/{index}",
            content_source="fallback",
        )
    second = writer.generate(
        owner="acme", repo="widget", path="docs/a.md", wrong="资迅", right="资讯",
    )
    assert first.body != second.body
    assert any(coda in second.body for coda in _ZH_CODA)


@pytest.mark.unit
def test_first_pr_of_a_repo_does_not_invent_a_coda_sentence():
    """新仓库的第一条：没有"本仓第几条"就不会硬塞一句额外收尾。"""
    content = _en_writer().generate(
        owner="brand-new", repo="repo", path="docs/a.md", wrong="recieve", right="receive",
    )
    for coda in _EN_CODA:
        assert coda not in content.body


@pytest.mark.unit
def test_fallback_with_no_evidence_stays_short_instead_of_generic():
    """连文件都没有时，宁可只说这一句，也不要用通用收尾凑长度。"""
    content = PRContentWriter(FakeGitHub(ZH_README)).generate(
        owner="acme", repo="widget", path="", kind="typo", wrong="资迅", right="资讯",
    )
    assert content.body
    assert len(content.body.splitlines()) <= 2
    _assert_no_generic_coda(content)
