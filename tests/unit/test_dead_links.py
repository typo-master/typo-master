"""
文档死链检测（相对路径断链 + 锚点断链）。

为什么值得单独做一条链路：错词修复的教训是「值不值钱看维护者认不认」，死链
比错词更容易被认——一个 README 里指着不存在文件的链接，是读者真的会撞上的
问题，改一行就能修，不需要解释。但它也最容易误报：外链不该算（我们不联网、
也不该判断别人服务器）、图片链接、代码块里的示例路径都不该当成断链。

这组用例钉住判定口径；真实仓库上的命中清单由 T3 的端到端干跑给出。
"""

import pytest

from src.web3_typo_hunter.core import dead_links
from src.web3_typo_hunter.core.dead_links import LinkTarget, scan_markdown_links


def _targets(text, **kwargs):
    return [link.target for link in scan_markdown_links(text, **kwargs)]


@pytest.mark.unit
def test_relative_file_link_to_missing_file_is_dead():
    text = "See [the guide](./docs/missing.md) for details.\n"
    links = scan_markdown_links(text)
    assert len(links) == 1
    assert links[0].target == LinkTarget("docs/missing.md", None)
    assert links[0].is_local is True
    assert links[0].kind == "file"


@pytest.mark.unit
def test_relative_file_link_to_existing_file_is_not_dead():
    text = "See [the guide](./docs/guide.md).\n"
    links = scan_markdown_links(text, exists=lambda path: path == "docs/guide.md")
    assert links[0].resolves is True


@pytest.mark.unit
def test_directory_link_must_resolve_to_a_directory():
    text = "Browse the [core modules](src/core/) folder.\n"
    links = scan_markdown_links(text, exists=lambda path: path == "src/core/README.md")
    assert links[0].kind == "directory"
    assert links[0].resolves is True


@pytest.mark.unit
def test_directory_link_to_missing_directory_is_dead():
    text = "Browse the [docs](no-such-dir/).\n"
    links = scan_markdown_links(text, exists=lambda path: False)
    assert links[0].kind == "directory"
    assert links[0].resolves is False


@pytest.mark.unit
def test_anchor_link_checks_heading_in_same_file():
    text = "# Top\n\nJump to [usage](#usage).\n\n## Usage\n"
    links = scan_markdown_links(text, exists=lambda path: True)
    assert links[0].kind == "anchor"
    assert links[0].target.anchor == "usage"
    assert links[0].resolves is True


@pytest.mark.unit
def test_anchor_link_to_missing_heading_is_dead():
    text = "# Top\n\nJump to [usage](#nope).\n\n## Usage\n"
    links = scan_markdown_links(text, exists=lambda path: True)
    assert links[0].resolves is False


@pytest.mark.unit
def test_cross_file_anchor_uses_the_other_files_headings():
    text = "Read [setup](docs/setup.md#install) first.\n"
    other = "# Setup\n\n## Install\n\nRun it.\n"
    links = scan_markdown_links(
        text,
        exists=lambda path: path == "docs/setup.md",
        read=lambda path: other if path == "docs/setup.md" else None,
    )
    assert links[0].kind == "anchor"
    assert links[0].resolves is True


@pytest.mark.unit
def test_external_links_are_ignored():
    text = "See [the spec](https://example.com/spec) and [mail](mailto:a@b.c).\n"
    links = scan_markdown_links(text, exists=lambda path: False)
    assert links[0].is_local is False
    assert links[0].kind == "external"
    # 外链不进断链判定：不联网、也不替别人的服务器下结论。
    assert all(not link.is_local for link in links)


@pytest.mark.unit
def test_image_links_are_ignored_as_text_targets():
    text = "![logo](assets/logo.png)\n"
    links = scan_markdown_links(text, exists=lambda path: False)
    assert links[0].is_image is True


@pytest.mark.unit
def test_code_fences_are_not_scanned():
    text = "```\n[example](./nowhere.md)\n```\n"
    assert scan_markdown_links(text, exists=lambda path: False) == []


@pytest.mark.unit
def test_parent_relative_paths_are_normalised():
    text = "Back to [readme](../README.md).\n"
    links = scan_markdown_links(
        text, source_path="docs/guide.md", exists=lambda path: path == "README.md"
    )
    assert links[0].target.path == "README.md"


@pytest.mark.unit
def test_title_suffix_is_stripped_from_target():
    text = 'See [guide](./docs/guide.md "the guide").\n'
    links = scan_markdown_links(text, exists=lambda path: path == "docs/guide.md")
    assert links[0].target.path == "docs/guide.md"


@pytest.mark.unit
def test_url_encoded_spaces_resolve_to_real_path():
    text = "See [my doc](docs/my%20doc.md).\n"
    links = scan_markdown_links(text, exists=lambda path: path == "docs/my doc.md")
    assert links[0].resolves is True


@pytest.mark.unit
def test_bare_anchor_with_no_headings_is_dead():
    text = "Nothing here. [top](#top)\n"
    links = scan_markdown_links(text, exists=lambda path: True)
    assert links[0].resolves is False


@pytest.mark.unit
def test_reference_style_links_are_resolved():
    text = "See [the guide][guide].\n\n[guide]: ./docs/guide.md\n"
    links = scan_markdown_links(text, exists=lambda path: path == "docs/guide.md")
    assert links[0].target.path == "docs/guide.md"


@pytest.mark.unit
def test_unsafe_paths_are_never_followed_outside_the_repo():
    """``../../etc/passwd`` 这种目标不是「断链」，是不该去读。"""
    text = "See [outside](../../../etc/passwd).\n"
    links = scan_markdown_links(text, source_path="a/b/c.md", exists=lambda path: False)
    assert links[0].escapes_root is True
    assert links[0].resolves is False


@pytest.mark.unit
def test_dead_link_report_lists_only_dead_local_links():
    text = (
        "# Top\n\n"
        "[ok](./docs/guide.md) [gone](./docs/gone.md) [web](https://x.test)\n"
        "[same](#top) [nope](#nope)\n"
    )
    report = dead_links.find_dead_links(
        text,
        source_path="README.md",
        exists=lambda path: path == "docs/guide.md",
    )
    paths = sorted(item["target"] for item in report)
    assert paths == ["#nope", "docs/gone.md"]
    for item in report:
        # 每条都要能复核：哪一行、什么类型、为什么算断。
        assert item["line"] > 0
        assert item["kind"] in {"file", "directory", "anchor"}
        assert item["reason"]


@pytest.mark.unit
def test_cross_file_anchor_reports_path_and_anchor():
    text = "Read [setup](docs/setup.md#nope) first.\n"
    report = dead_links.find_dead_links(
        text,
        exists=lambda path: path == "docs/setup.md",
        read=lambda path: "# Setup\n\n## Install\n",
    )
    assert report[0]["target"] == "docs/setup.md#nope"
    assert report[0]["kind"] == "anchor"


@pytest.mark.unit
def test_unreadable_target_file_is_not_declared_dead():
    """读不到目标文件（>1MB / 权限 / 网络）时只确认文件存在，不猜锚点。"""
    text = "Read [setup](docs/setup.md#install) first.\n"
    report = dead_links.find_dead_links(
        text,
        exists=lambda path: path == "docs/setup.md",
        read=lambda path: None,
    )
    assert report == []


# --------------------------------------------------------------------------- #
# 6. 真仓库扫描的接线（网络层用假 client，验证「查不了要如实说查不了」）
# --------------------------------------------------------------------------- #

class _FakeGitHub:
    def __init__(self, files, *, truncated=False, readable=True):
        self.files = files
        self.truncated = truncated
        self.readable = readable
        self.reads = []

    def get_repository(self, owner, repo):
        if not self.readable:
            return {"message": "Not Found", "status_code": 404}
        return {"default_branch": "main"}

    def _make_request(self, method, url, **kwargs):
        if "git/trees" not in url:
            return {}
        return {
            "truncated": self.truncated,
            "tree": [{"path": p, "type": "blob"} for p in self.files],
        }

    def get_file_content(self, owner, repo, path):
        self.reads.append(path)
        return self.files.get(path)


@pytest.mark.unit
def test_scan_github_repo_finds_dead_links_in(filename="README.md"):
    fake = _FakeGitHub({
        "README.md": "# Top\n\n[gone](./docs/gone.md) [ok](docs/guide.md) [web](https://x.test)\n",
        "docs/guide.md": "# Guide\n\n## Install\n",
    })
    result = dead_links.scan_github_repo("acme", "docs", client=fake)
    assert result["checked"] == 2
    assert [d["target"] for d in result["dead"]] == ["docs/gone.md"]
    assert result["dead"][0]["repo"] == "acme/docs"
    assert result["dead"][0]["line"] == 3


@pytest.mark.unit
def test_scan_github_repo_reports_unreadable_tree_instead_of_clean():
    fake = _FakeGitHub({"README.md": "[gone](./x.md)\n"}, truncated=True)
    result = dead_links.scan_github_repo("acme", "docs", client=fake)
    # 文件清单被截断 = 查不了，不能报「0 条死链」。
    assert result["checked"] == 0
    assert result["error"]


@pytest.mark.unit
def test_scan_github_repo_marks_unreadable_files():
    fake = _FakeGitHub({"README.md": "[gone](./x.md)\n", "docs/big.md": None})
    result = dead_links.scan_github_repo("acme", "docs", client=fake)
    assert result["checked"] == 1
    assert "docs/big.md" in result["unreadable"]


@pytest.mark.unit
def test_repo_file_exists_uses_a_single_tree_call():
    fake = _FakeGitHub({}, readable=True)
    fake._make_request = lambda method, url, **kw: {
        "truncated": False,
        "tree": [{"path": "docs/guide.md", "type": "blob"},
                 {"path": "src/core/x.py", "type": "blob"}],
    }
    assert dead_links.repo_file_exists("acme", "docs", "docs/guide.md", client=fake) is True
    assert dead_links.repo_file_exists("acme", "docs", "src/core", client=fake) is True
    assert dead_links.repo_file_exists("acme", "docs", "nope.md", client=fake) is False


@pytest.mark.unit
def test_scan_github_repo_never_reads_resource_files_as_markdown():
    """``README.assets/x.png`` 不是文档：真仓实测证实它会扫出垃圾「链接」。"""
    fake = _FakeGitHub({
        "README.md": "# Top\n\n[ok](docs/guide.md)\n",
        "README.assets/logo.png": "binary-ish [x](./nope)\n",
        "docs/guide.md": "# Guide\n",
    })
    result = dead_links.scan_github_repo("acme", "docs", client=fake)
    assert result["dead"] == []
    assert "README.assets/logo.png" not in fake.reads
    assert dead_links.is_markdown_path("docs/a.mdx") is True
    assert dead_links.is_markdown_path("README.assets/logo.png") is False


@pytest.mark.unit
def test_github_slug_keeps_double_hyphen_from_ampersand():
    """真仓实测：``Installation & Quick Start`` 的锚点是两个连字符，压成一个
    会把合法链接（todo-for-ai/docs/FAQ.md）判死。"""
    assert dead_links.github_slug("Installation & Quick Start") == "installation--quick-start"
    assert dead_links.github_slug("Hello, World!") == "hello-world"
    assert dead_links.github_slug("A - B") == "a---b"


@pytest.mark.unit
def test_heading_accepts_both_github_and_handwritten_anchor_forms():
    text = "# Doc\n\n[a](#installation--quick-start) [b](#installation-quick-start)\n\n## Installation & Quick Start\n"
    links = dead_links.scan_markdown_links(text, exists=lambda path: True)
    # 两种写法都指向同一个真实标题，都不该判死。
    assert [link.resolves for link in links] == [True, True]
