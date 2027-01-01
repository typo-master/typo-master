"""PR 文案只能有一个生成入口：任何提交路径都不得回落到固定模板。

历史问题：`config/settings.py` 里的 `PR_TEMPLATE`（结尾是"祝项目越来越好！"）
经由 `core/pr_submitter.build_*_pr_body` 和 `processor/pr_creator` 两条链路绕过
`PRContentWriter`，同一段模板对所有仓库逐字复用。这些路径已下线，这里把它们
钉住：一旦有人再写回固定模板，测试会失败。全程 mock，不触网。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from src.web3_typo_hunter.core import pr_submitter
from src.web3_typo_hunter.core.pr_writer import PRContentWriter, _BAD_LINE_MARKERS
from src.web3_typo_hunter.processor.pr_creator import PRCreator


REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_MARKERS = ("祝项目越来越好", "感谢项目", "thanks for the project")


class FakeGitHub:
    """只回 README 的最小 GitHub 读客户端。"""

    def __init__(self, readme: str):
        self.readme = readme

    def get_readme(self, owner, repo):
        return self.readme


EN_README = (
    "# Widget\n\nA small widget library for building dashboards. "
    "Install it with pip and read the documentation for usage examples.\n"
)

ZH_README = (
    "# 小工具\n\n这是一个用于构建仪表盘的小型组件库，安装后即可使用。"
    "文档包含完整的示例和常见问题说明，欢迎提交改进建议。\n"
)


@pytest.mark.unit
def test_settings_no_longer_defines_a_pr_template():
    """`PR_TEMPLATE` 常量已删除；返回说明"模板是唯一被复用的垃圾文案来源"。"""
    from src.web3_typo_hunter.config import settings

    assert not hasattr(settings, "PR_TEMPLATE")


@pytest.mark.unit
def test_pr_submitter_has_no_template_body_builders():
    """死代码模板方法已删除，且模块不再导入 PR_TEMPLATE。"""
    for name in ("build_typo_pr_body", "build_translation_pr_body", "build_issue_fix_pr_body"):
        assert not hasattr(pr_submitter.PRSubmitter, name)
    source = Path(pr_submitter.__file__).read_text(encoding="utf-8")
    assert "PR_TEMPLATE" not in source


@pytest.mark.unit
@pytest.mark.parametrize("path", [
    "src/web3_typo_hunter/processor/pr_creator.py",
    "src/web3_typo_hunter/core/pr_submitter.py",
    "src/web3_typo_hunter/config/settings.py",
])
def test_no_template_marker_text_in_source(path):
    """源码里不再有任何"祝项目越来越好"式的固定收尾句。"""
    source = (REPO_ROOT / path).read_text(encoding="utf-8")
    for marker in TEMPLATE_MARKERS:
        assert marker not in source, f"{path} 仍含固定模板句式：{marker}"


@pytest.mark.unit
def test_pr_creator_generates_copy_through_content_writer():
    """pr_creator 的 PR 文案由 PRContentWriter 生成，而不是字符串模板。"""
    creator = PRCreator(
        token="", llm_client=None, github_client=FakeGitHub(EN_README)
    )
    title, body = creator._generate_pr_text(
        "acme",
        "widget",
        {"fixed_files": ["docs/API.md"], "fixes": {"docs/API.md": [
            {"typo": "recieve", "correction": "receive", "count": 2},
        ]}},
        pr_title=None,
        pr_body=None,
    )
    assert title and body
    assert "docs/API.md" in body
    for marker in TEMPLATE_MARKERS:
        assert marker not in body


@pytest.mark.unit
def test_pr_creator_fallback_is_bound_to_the_actual_change():
    """LLM 缺失时，兜底文案也必须只描述这次真正改动的文件。"""
    creator = PRCreator(token="", llm_client=None, github_client=FakeGitHub(ZH_README))
    _, first = creator._generate_pr_text(
        "acme", "widget",
        {"fixed_files": ["docs/intro.md"], "fixes": {"docs/intro.md": [
            {"typo": "recieve", "correction": "receive", "count": 1},
        ]}},
        pr_title=None, pr_body=None,
    )
    _, second = creator._generate_pr_text(
        "acme", "widget",
        {"fixed_files": ["src/parse.py"], "fixes": {"src/parse.py": [
            {"typo": "lenght", "correction": "length", "count": 3},
        ]}},
        pr_title=None, pr_body=None,
    )
    assert "docs/intro.md" in first and "src/parse.py" not in first
    assert "src/parse.py" in second and "docs/intro.md" not in second
    assert first != second


@pytest.mark.unit
def test_content_writer_is_the_only_pr_copy_entry_point():
    """除 PRContentWriter 外，src 下没有别的地方在使用已删除的模板常量。"""
    offenders = []
    for path in (REPO_ROOT / "src").rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        source = path.read_text(encoding="utf-8", errors="ignore")
        if "PR_TEMPLATE" in source and "_PR_TEMPLATE_PATHS" not in source:
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert offenders == []


@pytest.mark.unit
def test_writer_keeps_bad_line_markers_consistent_with_the_gate():
    """writer 的过滤标记必须覆盖闸门认定的模板特征，否则模板会绕过去。"""
    from src.web3_typo_hunter.core.pr_quality import _BAD_COPY_MARKERS

    assert "祝项目越来越好" in _BAD_LINE_MARKERS
    assert "祝项目越来越好" in _BAD_COPY_MARKERS
