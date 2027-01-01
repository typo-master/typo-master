"""干跑对照：同一批候选，旧固定模板 vs 现场文案，闸门判定差多少。

不触网、不花钱：仓库文档用样例文本喂给 FakeGitHub，LLM 关掉（现场兜底就是
「AI 不可用时仍然按本次改动写」的那条线），错词/文件用上一轮真实候选的形态。

每条候选两种正文：
- ``old``：2026-10 ~ 2027-01 实际提交过的固定模板（``pr_quality._TEMPLATE_POOL``
  里的第一份），逐字复制，只把文件名替换成本次候选；
- ``new``：``PRContentWriter.generate`` 现场生成的正文（LLM 关闭 → 兜底取证）。

判定用生产同一套闸门：``pr_quality.check_copy_template(title, body)``，同时给出
与已知模板池的最大相似度，便于看分布而不只是看 PASS/FAIL。

用法（离线）::

    venv311/bin/python src/scripts/dry_run_copy_compare.py

结论写进 ``docs/design/2027-01-02-ai-written-pr-issue-copy.md`` §8。
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import src.web3_typo_hunter.core.pr_history as pr_history  # noqa: E402
import src.web3_typo_hunter.core.pr_quality as pr_quality  # noqa: E402
from src.web3_typo_hunter.core.pr_writer import PRContentWriter  # noqa: E402

#: 样例仓：一个英文文档仓、一个中文文档仓，外加一份没有 README 的冷启动仓。
SAMPLE_REPOS = {
    "widget": {
        "readme": (
            "# Widget\n\nA small widget library for building dashboards. "
            "Install it with pip and read the documentation for usage examples.\n\n"
            "## Configuration\n\nSet the output format with `--format`; the default is `json`.\n"
        )
    },
    "xiaogongju": {
        "readme": (
            "# 小工具\n\n这是一个用于构建仪表盘的小型组件库，安装后即可使用。\n"
            "文档包含完整的示例和常见问题说明，欢迎提交改进建议。\n"
        )
    },
    "bare": {"readme": ""},
}

#: 候选形态来自上一轮真实干跑（``.vibe-anchor`` 里 t3_dryrun 的样例），
#: 这里只保留可比对的最小字段。
SAMPLE_CANDIDATES: List[Dict[str, Any]] = [
    {"owner": "acme", "repo": "widget", "kind": "typo",
     "wrong": "recieve", "right": "receive", "path": "README.md",
     "files": ["README.md"], "lang": "en"},
    {"owner": "acme", "repo": "widget", "kind": "typo",
     "wrong": "dependancy", "right": "dependency", "path": "docs/install.md",
     "files": ["docs/install.md"], "lang": "en"},
    {"owner": "acme", "repo": "widget", "kind": "typo_batch",
     "wrong": "occured", "right": "occurred", "path": "README.md",
     "files": ["README.md", "docs/install.md"], "lang": "en"},
    {"owner": "acme", "repo": "xiaogongju", "kind": "typo",
     "wrong": "安庒", "right": "安装", "path": "README.md",
     "files": ["README.md"], "lang": "zh"},
    {"owner": "acme", "repo": "xiaogongju", "kind": "typo_batch",
     "wrong": "最好张", "right": "最重要", "path": "docs/quickstart.md",
     "files": ["docs/quickstart.md", "README.md"], "lang": "zh"},
    {"owner": "acme", "repo": "bare", "kind": "typo",
     "wrong": "installtion", "right": "installation", "path": "setup.py",
     "files": ["setup.py"], "lang": "en"},
]

OLD_TEMPLATE_EN = """## Fix typos

This PR fixes some spelling mistakes in documentation and code comments to improve readability.

### Changed files

- `{file}`

No functional behavior is affected; this is a text-only correction.

Thanks for the project!"""

OLD_TEMPLATE_ZH = """## 修复拼写错误

这个PR修复了文档和代码注释中的一些拼写错误，提高了代码的可读性。

### 修复内容

- `{file}`

没有功能上的改动，只是文本修正。

祝项目越来越好！"""


class FakeGitHub:
    """只实现文案需要的读接口；全部来自 SAMPLE_REPOS，不触网。"""

    def __init__(self, repos: Dict[str, Dict[str, str]]):
        self.repos = repos

    def get_readme(self, owner: str, repo: str):
        return (self.repos.get(repo) or {}).get("readme", "")

    def get_contributing_guide(self, owner: str, repo: str):
        return None

    def get_pull_request_template(self, owner: str, repo: str):
        return None

    def get_repository(self, owner: str, repo: str):
        return {}


def old_copy(candidate: Dict[str, Any]) -> str:
    template = OLD_TEMPLATE_ZH if candidate["lang"] == "zh" else OLD_TEMPLATE_EN
    return template.format(file=candidate["path"])


def old_copy_without_coda(candidate: Dict[str, Any]) -> str:
    """旧模板去掉那句固定致谢——关键词黑名单失效了，骨架还能不能兜住。

    这一步专门回答「换个致谢词是不是就能混过去」：如果能，闸门就只是黑名单。
    """
    coda = "祝项目越来越好！" if candidate["lang"] == "zh" else "Thanks for the project!"
    return old_copy(candidate).replace(coda, "").strip()


def new_copy(candidate: Dict[str, Any]) -> tuple:
    writer = PRContentWriter(FakeGitHub(SAMPLE_REPOS), llm_client=None)
    single = candidate["kind"] == "typo"
    content = writer.generate(
        owner=candidate["owner"],
        repo=candidate["repo"],
        path=candidate["path"],
        kind=candidate["kind"],
        wrong=candidate["wrong"] if single else None,
        right=candidate["right"] if single else None,
        files=candidate["files"],
        details=f"- `{candidate['wrong']}` -> `{candidate['right']}` in `{candidate['path']}`",
    )
    return content.title, content.body, content.generated_by


def _similarity(body: str) -> Optional[float]:
    """与模板池的最大相似度（阈值压到 0，只要算得出就返回原始分数看分布）。

    ``template_similarity`` 默认阈值 0.30，低于它直接返回 ``None``；干跑要看的是
    「离阈值多远」，所以这里用 0.0 放开，让每条正文都拿到一个分数。
    """
    best = pr_quality.template_similarity(body, threshold=0.0)
    return None if best is None else round(float(best["similarity"]), 4)


def run() -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    for candidate in SAMPLE_CANDIDATES:
        repo_full = f"{candidate['owner']}/{candidate['repo']}"

        old_body = old_copy(candidate)
        old_title = "Fix typos" if candidate["lang"] == "en" else "修复拼写错误"
        old_verdict = pr_quality.check_copy_template(old_title, old_body)
        # 去掉固定致谢：关键词全不命中，只有骨架相似度还拦得住。
        stripped_body = old_copy_without_coda(candidate)
        stripped_verdict = pr_quality.check_copy_template(old_title, stripped_body)

        new_title, new_body, generated_by = new_copy(candidate)
        new_verdict = pr_quality.check_copy_template(new_title, new_body)

        rows.append(
            {
                "repo": repo_full,
                "kind": candidate["kind"],
                "file": candidate["path"],
                "old_title": old_title,
                "old_verdict": old_verdict,
                "old_similarity": _similarity(old_body),
                "stripped_verdict": stripped_verdict,
                "stripped_similarity": _similarity(stripped_body),
                "new_title": new_title,
                "new_body": new_body,
                "new_verdict": new_verdict,
                "new_similarity": _similarity(new_body),
                "new_generated_by": generated_by,
                "new_chars": len(new_body),
            }
        )

    def passed(verdict: Optional[str]) -> bool:
        return verdict is None

    old_pass = sum(1 for r in rows if passed(r["old_verdict"]))
    stripped_pass = sum(1 for r in rows if passed(r["stripped_verdict"]))
    new_pass = sum(1 for r in rows if passed(r["new_verdict"]))
    old_sims = [r["old_similarity"] for r in rows if r["old_similarity"] is not None]
    stripped_sims = [
        r["stripped_similarity"] for r in rows if r["stripped_similarity"] is not None
    ]
    new_sims = [r["new_similarity"] for r in rows if r["new_similarity"] is not None]
    distinct_new = len({r["new_body"] for r in rows})

    return {
        "candidates": len(rows),
        "old_pass": old_pass,
        "stripped_pass": stripped_pass,
        "new_pass": new_pass,
        "old_sim": _describe(old_sims),
        "stripped_sim": _describe(stripped_sims),
        "new_sim": _describe(new_sims),
        "new_distinct_bodies": f"{distinct_new}/{len(rows)}",
        "rows": rows,
    }


def _describe(values: List[float]) -> Dict[str, Any]:
    if not values:
        return {"count": 0, "min": None, "median": None, "max": None}
    return {
        "count": len(values),
        "min": round(min(values), 4),
        "median": round(statistics.median(values), 4),
        "max": round(max(values), 4),
    }


def render(report: Dict[str, Any]) -> str:
    lines = [
        f"候选 {report['candidates']} 条",
        f"过闸：旧模板原样 {report['old_pass']}/{report['candidates']}"
        f"  ·  旧模板去掉固定致谢 {report['stripped_pass']}/{report['candidates']}"
        f"  ·  现场文案 {report['new_pass']}/{report['candidates']}",
        f"与模板池最大相似度：旧 {report['old_sim']}",
        f"  去致谢 {report['stripped_sim']}",
        f"  新 {report['new_sim']}",
        f"现场文案互不相同：{report['new_distinct_bodies']}",
        "",
        "| 仓库 | kind | 旧判定 | 旧相似度 | 去致谢判定 | 去致谢相似度 | 新判定 | 新相似度 | 新标题 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in report["rows"]:
        lines.append(
            "| {repo} | {kind} | {old} | {oldsim} | {stripped} | {stripsim} | {new} | {newsim} | {title} |".format(
                repo=row["repo"],
                kind=row["kind"],
                old=row["old_verdict"] or "pass",
                oldsim=row["old_similarity"],
                stripped=row["stripped_verdict"] or "pass",
                stripsim=row["stripped_similarity"],
                new=row["new_verdict"] or "pass",
                newsim=row["new_similarity"],
                title=row["new_title"].replace("|", "\\|"),
            )
        )
    return "\n".join(lines)


if __name__ == "__main__":
    # 账本指向临时文件，避免干跑污染本仓 PR 记忆里的「第几条」轮换。
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="copy-compare-"))
    pr_history.LEDGER_PATH = tmp / "pr_history.jsonl"
    pr_history.DOC_PATH = tmp / "saved-pr-history.md"

    report = run()
    print(render(report))
    print()
    print(json.dumps({"summary": {k: v for k, v in report.items() if k != "rows"}}, ensure_ascii=False))
