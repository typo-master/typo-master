"""
自有仓扫描：在自己能写的仓库里定向找错词。

为什么单独测这条路径：发现侧原本是全球代码搜索（命中谁算谁，绝大多数是陌生仓），
授权侧只认「自己的仓」，两边一撞产出必然是 0。这里测的是新路径本身，以及它的
降级行为 —— 仓库读不到、树被截断、没有 Markdown，都不能把整轮扫描打断。
"""

import pytest

from src.web3_typo_hunter.core import owned_repo_scan
from src.web3_typo_hunter.core.owned_repo_scan import (
    MAX_DOCS_PER_REPO,
    count_known_typos,
    scan_repo,
    scan_writable_repos,
)

KNOWN = (("seperate", "separate"), ("recieve", "receive"), ("occured", "occurred"))


class _FakeClient:
    """最小假 client：计住每个仓库读了几次文件。"""

    API_BASE = "https://api.github.com"

    def __init__(self, *, docs=None, stars=10, truncate=False, unreadable=False, boom=False):
        self.docs = docs if docs is not None else {}
        self.stars = stars
        self.truncate = truncate
        self.unreadable = unreadable
        self.boom = boom
        self.reads = []

    def get_repository(self, owner, repo):
        if self.boom:
            raise RuntimeError("network down")
        if self.unreadable:
            return {"status_code": 404, "message": "Not Found"}
        return {"full_name": f"{owner}/{repo}", "stargazers_count": self.stars,
                "default_branch": "main", "permissions": {"push": True}}

    def _make_request(self, method, url, **kwargs):
        if self.boom:
            raise RuntimeError("network down")
        return {
            "truncated": self.truncate,
            "tree": [{"path": path, "type": "blob"} for path in self.docs]
                  + [{"path": "src/main.py", "type": "blob"}],
        }

    def get_file_content(self, owner, repo, path):
        self.reads.append(path)
        return self.docs.get(path)


# --------------------------------------------------------------------------- #
# 计数
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_counts_known_typos_per_word():
    text = "This seperate file will recieve it. Seperate again, seperate."
    assert count_known_typos(text, KNOWN) == {"seperate": 3, "recieve": 1}


@pytest.mark.unit
def test_no_typos_gives_empty_mapping():
    assert count_known_typos("perfectly fine text", KNOWN) == {}


@pytest.mark.unit
def test_filters_honour_caller_callbacks():
    """过滤规则由调用方传入：计数与替换必须同一套口径，否则处数虚高。"""
    text = "seperate in code\nseperate in prose"
    counts = count_known_typos(
        text, KNOWN,
        pos_in_ranges=lambda t, pos: pos < 17,   # 前一段算「围栏代码块」
        path_like=lambda t, pos: False,
    )
    assert counts == {"seperate": 1}


# --------------------------------------------------------------------------- #
# 单仓扫描
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_scan_repo_counts_docs_and_typos():
    docs = {"README.md": "please seperate this", "docs/a.md": "we recieve it"}
    client = _FakeClient(docs=docs, stars=42)
    scan = scan_repo("acme/widget", known_typos=KNOWN, client=client)
    assert scan.error == ""
    assert scan.stars == 42
    assert scan.docs_scanned == 2
    assert scan.estimated_typos == 2
    assert scan.files == {"README.md": {"seperate": 1}, "docs/a.md": {"recieve": 1}}
    # 非 Markdown 文件不该被读
    assert "src/main.py" not in client.reads


@pytest.mark.unit
def test_readme_is_preferred_and_doc_cap_applies():
    docs = {f"docs/zz{i}.md": "nothing" for i in range(MAX_DOCS_PER_REPO + 5)}
    docs["README.md"] = "please seperate this"
    client = _FakeClient(docs=docs)
    scan = scan_repo("acme/widget", known_typos=KNOWN, client=client)
    assert "README.md" in client.reads
    assert len(scan.files) == 1
    assert len(client.reads) <= MAX_DOCS_PER_REPO


@pytest.mark.unit
def test_scan_skips_files_without_typos():
    client = _FakeClient(docs={"README.md": "all good here"})
    scan = scan_repo("acme/widget", known_typos=KNOWN, client=client)
    assert scan.files == {}
    assert scan.estimated_typos == 0
    assert scan.docs_scanned == 1


@pytest.mark.unit
def test_unreadable_repo_is_reported_not_raised():
    scan = scan_repo("acme/widget", known_typos=KNOWN, client=_FakeClient(unreadable=True))
    assert scan.estimated_typos == 0
    assert "not readable" in scan.error


@pytest.mark.unit
def test_network_error_is_reported_not_raised():
    scan = scan_repo("acme/widget", known_typos=KNOWN, client=_FakeClient(boom=True))
    assert scan.error
    assert scan.estimated_typos == 0


@pytest.mark.unit
def test_truncated_tree_is_reported():
    """树被截断时不能「猜」：宁可报错也不给出偏低的处数。"""
    scan = scan_repo("acme/widget", known_typos=KNOWN, client=_FakeClient(truncate=True))
    assert "truncated" in scan.error


@pytest.mark.unit
def test_no_markdown_docs_is_reported():
    scan = scan_repo("acme/widget", known_typos=KNOWN, client=_FakeClient(docs={}))
    assert "no markdown docs" in scan.error


@pytest.mark.unit
def test_bad_repo_name_rejected():
    scan = scan_repo("not-a-repo", known_typos=KNOWN, client=_FakeClient(docs={}))
    assert "owner/name" in scan.error


@pytest.mark.unit
def test_candidate_shape_matches_orchestrator_expectations():
    """下游 `_count_typos_in_files`/排序需要 owner/repo_name/files/estimated_typos。"""
    client = _FakeClient(docs={"README.md": "please seperate this"}, stars=7)
    scan = scan_repo("Acme/Widget", known_typos=KNOWN, client=client)
    candidate = scan.as_candidate()
    assert candidate["owner"] == "Acme"
    assert candidate["repo_name"] == "Widget"
    assert candidate["stars"] == 7
    assert candidate["estimated_typos"] == 1
    assert candidate["files"] == {"README.md": {"seperate": 1}}


# --------------------------------------------------------------------------- #
# 批量
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_scan_writable_stops_at_max_repos():
    client = _FakeClient(docs={"README.md": "please seperate this"})
    scans = scan_writable_repos(
        ["a/1", "a/2", "a/3", "a/4"], known_typos=KNOWN, client=client, max_repos=2
    )
    assert len(scans) == 2


@pytest.mark.unit
def test_scan_writable_keeps_only_hits_and_errors():
    class _Mixed(_FakeClient):
        def get_repository(self, owner, repo):
            if repo == "missing":
                return {"status_code": 404}
            return super().get_repository(owner, repo)

    client = _Mixed(docs={"README.md": "please seperate this"})
    scans = scan_writable_repos(["a/hit", "a/missing"], known_typos=KNOWN, client=client)
    assert {s.repo for s in scans} == {"a/hit", "a/missing"}
    assert next(s for s in scans if s.repo == "a/missing").error
