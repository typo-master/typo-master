"""
PR Quality Gate — 提交前的最后一道硬校验，专门用来挡住垃圾 PR。

垃圾 PR 的常见形态（全部可判定）：
1. **改动太小**：只改 1 个 typo / 只改 1 行 —— 维护者眼里的 noise
2. **改动可疑**：改的是代码标识符、URL、配置键、版本号
3. **低价值仓库**：星标太少、刚被拒过、已经堆了待评审 PR
4. **重复**：同仓库同文件同错词已经提过
5. **文案像模板**：夹带 AI/致谢/“祝项目越来越好”之类
6. **碰了不该碰的仓库**：别人名下且未显式 opt-in（默认拒绝，见 ``contribution_scope``）

本模块把这些做成**结构化判定**，返回 ``{ok, code, reasons, metrics}``。
所有 PR 提交路径（typo / bug / security / issue / 翻译 / agent 工具）在
真正写入 GitHub 之前都必须过这一关；失败时返回可读原因，绝不静默提交。
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# 判定码：调用方与测试都用这些稳定的字符串，不依赖文案。
TOO_SMALL = "too_small"
SUSPICIOUS_TARGET = "suspicious_target"
LOW_VALUE_REPO = "low_value_repo"
DUPLICATE = "duplicate"
TEMPLATED_COPY = "templated_copy"
RECENTLY_REJECTED = "recently_rejected"
TOO_MANY_PENDING = "too_many_pending"
FOREIGN_REPO = "foreign_repo"  # 别人名下的仓库且未显式 opt-in（2027-01-01 起默认拒绝）
# 「明确不可碰」的两种：用户自己屏蔽（blocklist），维护者拉黑/要求停止（pr_memory）。
# 单独成码是为了让人一眼看出该去找谁，而不是笼统地以为「这库我们没登记」。
BLOCKED_BY_USER = "blocked_by_user"
BLOCKED_BY_MAINTAINER = "blocked_by_maintainer"

# 默认阈值（可从 config.yml 的 pr 段覆盖）。
DEFAULT_MIN_TYPOS_FOR_PR = 3
DEFAULT_MIN_STARS_FOR_PR = 100
DEFAULT_MAX_CHANGED_LINES = 40

# 替代通道：3 处硬阈值会把“2 处但很显眼”的仓库全部挡死（40 个真实仓扫描里
# 只有 2 个凑够 3 处）。高星（≥500）仓库允许 2 处进入，其余仍按默认阈值拦。
HIGH_VALUE_ALT_STARS = 500
HIGH_VALUE_ALT_TYPOS = 2

# 出闸账本（gate_log）：每一次 ``check_candidate`` 都写一行，过闸与被挡都写。
#
# 为什么要单独记：产品唯一的核心指标是「合并且有价值的 PR / 提交的 PR」，
# 而「过闸候选率」的分母是**所有提交尝试**。被闸门挡掉的候选此前一条都不留痕，
# 于是「挡掉了 12 个垃圾候选」和「根本没找到候选」在汇报里长得一模一样，
# 也判断不了某次收紧是挡住垃圾还是误杀了好候选。
_GATE_LOG_HOME = Path(__file__).resolve().parents[3] / "data"
#: 路径可在测试里用 ``monkeypatch.setattr`` 换掉。
GATE_LOG_PATH: Path = _GATE_LOG_HOME / "gate_log.jsonl"
#: 总开关：干跑脚本可临时关掉，默认必须开着。
GATE_LOG_ENABLED: bool = os.environ.get("TYPOMASTER_GATE_LOG", "1") not in {"0", "off", "false"}


def _write_gate_row(row: Dict[str, Any]) -> None:
    """追加一行出闸记录。任何失败都只进日志，绝不打断提交流程。"""
    if not GATE_LOG_ENABLED:
        return
    try:
        path = Path(GATE_LOG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    except Exception as exc:  # pragma: no cover - 账本损坏不应阻断提交
        logger.warning("出闸记录写入失败（提交照常继续）: %s", exc)


def _record_gate_outcome(verdict: "QualityVerdict") -> None:
    """把一次判定落到出闸账本。"""
    metrics = dict(verdict.metrics or {})
    _write_gate_row({
        "ok": bool(verdict.ok),
        "code": str(verdict.code or ""),
        "repo": str(metrics.get("repo") or ""),
        "kind": str(metrics.get("kind") or ""),
        "path": str(metrics.get("path") or ""),
        "reasons": [str(r) for r in (verdict.reasons or [])],
        "metrics": metrics,
        "at": datetime.now(timezone.utc).isoformat(),
    })


def gate_log_summary(path: Optional[Path] = None) -> Dict[str, Any]:
    """把出闸账本聚合成过闸率与判定码分布（不查网络、不改账本）。

    ``pass_rate`` 的分母是所有尝试（含被挡），空账本返回 ``None``：
    没有数据 != 零过闸率。
    """
    target = Path(path) if path is not None else Path(GATE_LOG_PATH)
    attempts = 0
    passed = 0
    codes: Dict[str, int] = {}
    by_repo: Dict[str, int] = {}
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        attempts += 1
        if row.get("ok") is True:
            passed += 1
        else:
            code = str(row.get("code") or "unknown")
            codes[code] = codes.get(code, 0) + 1
        repo = str(row.get("repo") or "")
        if repo:
            by_repo[repo] = by_repo.get(repo, 0) + 1
    return {
        "attempts": attempts,
        "passed": passed,
        "blocked": attempts - passed,
        "pass_rate": (passed / attempts) if attempts else None,
        "codes": codes,
        "by_repo": by_repo,
    }


def _load_pr_thresholds() -> Dict[str, int]:
    """从 config.yml 的 ``pr`` 段读阈值（缺失或异常时回退默认值）。"""
    values = {
        "min_typos_for_pr": DEFAULT_MIN_TYPOS_FOR_PR,
        "min_stars_for_pr": DEFAULT_MIN_STARS_FOR_PR,
    }
    try:
        import yaml
        from pathlib import Path

        root = Path(__file__).resolve().parents[3]
        path = root / "config.yml"
        if not path.is_file():
            return values
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        pr = data.get("pr") if isinstance(data, dict) else None
        if isinstance(pr, dict):
            for key in ("min_typos_for_pr", "min_stars_for_pr"):
                try:
                    values[key] = max(1, int(pr.get(key, values[key])))
                except (TypeError, ValueError):
                    pass
    except Exception:  # pragma: no cover - config read must never block
        pass
    return values

_BAD_COPY_MARKERS = (
    "generated with", "generated by", "co-authored-by: claude", "claude code",
    "🤖", "as an ai", "祝项目越来越好", "感谢项目", "thanks for the project",
)

# ---------------------------------------------------------------------- #
# 模板相似度：换词但骨架不变，也是模板
# ---------------------------------------------------------------------- #
#
# 关键词黑名单只能抓「祝项目越来越好」这类固定句；把每个词换一个同义词、
# 句式不变，仍然一眼是批量生成的东西，维护者照样关掉。这里用**归一化后的
# n-gram 重叠率**（Dice 系数）对比「已知模板池」，抓的是骨架重复：
# - 中文按 3-gram（字），因为中文没有空格分词，字级 3-gram 足够表达句式；
# - 英文/混排按 2-gram（词），词级 bigram 对「换动词、换致谢」不敏感。
#
# 校准（2027-01-02，见 docs/design/2027-01-02-ai-written-pr-issue-copy.md）：
#   与旧模板同结构换词 0.43~0.53（必须挡）；真实按现场写的正文 0.00~0.12（不能误杀）。
# 阈值取 0.30，离两侧都留足余量。
TEMPLATE_SIMILARITY_THRESHOLD = 0.30
#: 低于这个长度的正文不做相似度判定（一两条改动清单天然和什么都像）。
TEMPLATE_SIMILARITY_MIN_CHARS = 40
#: 「同一仓库里又发一份几乎逐字相同的说明」的阈值。比模板池高得多：
#: 这里只抓真正的复制品，换了说法的正文不会被误伤。
REPEAT_BODY_SIMILARITY_THRESHOLD = 0.75

#: 已知模板池。旧产品的固定正文（2026-10 goto 2027-01 实际提交过的形态）：
#: 只要有新文案和它骨架重合，就没必要等维护者来告诉我们「又发了一样的东西」。
_TEMPLATE_POOL = (
    """## 修复拼写错误

这个PR修复了文档和代码注释中的一些拼写错误，提高了代码的可读性。

### 修复内容

- `docs/API.md`
- `README.md`

没有功能上的改动，只是文本修正。

祝项目越来越好！""",
    """## 修复拼写错误

修复了文档和代码注释中的拼写错误，提高了代码的可读性。

### 修改文件

- `docs/API.md`
- `README.md`

没有功能上的改动，只是文本修正。

感谢项目！""",
    """## Fix typos

This PR fixes some spelling mistakes in documentation and code comments to improve readability.

### Changed files

- `docs/API.md`
- `README.md`

No functional changes, only text corrections.""",
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_COPY_STRIP_RE = re.compile(r"[`*_>#\[\]()\-|:;,.!?\"'~=+/\\]+")


def _copy_shingles(text: str, *, n: int = 3) -> set:
    """把正文归一化成可比较的 n-gram 集合。

    中文正文（含中英混排但以中文为主）走字符 3-gram；纯英文走词 2-gram。
    标点、Markdown 标记、大小写全部抹平，只比较「说法」本身。
    """
    if not isinstance(text, str) or not text.strip():
        return set()
    lowered = text.lower()
    cleaned = _COPY_STRIP_RE.sub(" ", lowered)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return set()
    if _CJK_RE.search(cleaned):
        compact = cleaned.replace(" ", "")
        return {compact[i:i + n] for i in range(len(compact) - n + 1)}
    words = cleaned.split()
    if len(words) < 2:
        return {words[0]} if words else set()
    return {"_".join(words[i:i + 2]) for i in range(len(words) - 1)}


def copy_similarity(left: str, right: str) -> float:
    """两份正文的说法重合度（Dice 系数，0.0~1.0）。

    用 Dice 而不是 Jaccard：短正文加到长正文里会被分母稀释，而我们要的正是
    「新正文是不是同一骨架的又一个副本」。0 表示毫无共同说法，1 表示逐字同义。
    """
    a = _copy_shingles(left)
    b = _copy_shingles(right)
    if not a or not b:
        return 0.0
    return round(2 * len(a & b) / (len(a) + len(b)), 4)


def template_similarity(
    body: str,
    *,
    samples: Optional[List[str]] = None,
    threshold: float = TEMPLATE_SIMILARITY_THRESHOLD,
) -> Optional[Dict[str, Any]]:
    """正文与「已知模板池」的最大相似度；超过阈值时返回对照信息。

    返回 ``None`` 表示不构成模板；否则返回 ``{similarity, threshold, sample}``，
    ``sample`` 是与之最像的那份正文的开头片段，便于人复核「到底像在哪」。
    """
    if not isinstance(body, str) or len(body.strip()) < TEMPLATE_SIMILARITY_MIN_CHARS:
        return None
    candidates: List[str] = list(_TEMPLATE_POOL)
    if samples:
        candidates.extend(s for s in samples if isinstance(s, str) and s.strip())
    return _best_copy_match(body, candidates, threshold=threshold)


def repeat_of_past_body(
    body: str,
    past_bodies: List[str],
    *,
    threshold: float = REPEAT_BODY_SIMILARITY_THRESHOLD,
) -> Optional[Dict[str, Any]]:
    """这条正文是不是本仓上一条正文的「换个数字再说一遍」。

    和模板池分开判、阈值也高得多（0.75）：模板池比的是「骨架是不是旧模板」，
    这里比的是「同一仓库里我们是不是又发了一份几乎逐字相同的说明」。
    同一个仓、真的换了说法的正文相似度通常远低于这个线，不会被误杀。
    """
    if not isinstance(body, str) or not past_bodies:
        return None
    return _best_copy_match(body, list(past_bodies), threshold=threshold)


def _best_copy_match(
    body: str, candidates: List[str], *, threshold: float
) -> Optional[Dict[str, Any]]:
    if not isinstance(body, str) or len(body.strip()) < TEMPLATE_SIMILARITY_MIN_CHARS:
        return None
    best: Optional[Dict[str, Any]] = None
    for sample in candidates:
        if not isinstance(sample, str) or not sample.strip():
            continue
        score = copy_similarity(body, sample)
        if best is None or score > best["similarity"]:
            snippet = re.sub(r"\s+", " ", sample).strip()[:160]
            best = {"similarity": score, "threshold": threshold, "sample": snippet}
    if best is None or best["similarity"] < threshold:
        return None
    return best

# 不该被“拼写修复”触碰的目标：标识符、URL、版本号、配置键。
# 只把“像代码符号”的行当成危险目标：含下划线的多词标识符或函数调用。
_CODE_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{2,}[A-Za-z0-9_]*\(?$")
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")
_VERSION_RE = re.compile(r"^\s*v?\d+(?:\.\d+){1,3}\s*$", re.IGNORECASE)
_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\|\\\\")


@dataclass
class QualityVerdict:
    ok: bool
    code: str = ""
    reasons: List[str] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "code": self.code, "reasons": self.reasons, "metrics": self.metrics}


def meets_bundle_threshold(typos_fixed: int, stars: Optional[int], min_items: int) -> bool:
    """处数是否达到聚合阈值（含高星替代通道）。

    闸门与 ``contribution_orchestrator`` 的聚合前检查必须同一口径，否则会出现
    “编排层先按 3 处扔掉、闸门却愿意放行 2 处高星候选”的漏斗损耗。
    """
    if typos_fixed >= min_items:
        return True
    return (stars is not None and stars >= HIGH_VALUE_ALT_STARS
            and typos_fixed >= HIGH_VALUE_ALT_TYPOS)


def value_score(
    *,
    typos_fixed: int = 0,
    files_changed: int = 0,
    stars: Optional[int] = None,
    changed_lines: int = 0,
) -> Dict[str, Any]:
    """把一次候选折算成 0~100 的价值分与 A/B/C/D 分级。

    只作**排序信号**，不参与 ``check_candidate`` 的 ok 判定——闸门决定“能不能提”，
    价值分决定“先提哪个”。权重按“维护者眼里的可见价值”排：处数 > 文件数 > 星标 > 体量，
    体量是减分项（diff 越大越难评审）。

    参考点：
      0 处 0 文件          → 0 分 D
      3 处 1 文件 100 星   → 40 分 C
      7 处 5 文件 500 星   → 85 分 A
    """
    typo_part = min(40, max(0, int(typos_fixed or 0)) * 8)
    file_part = min(24, max(0, int(files_changed or 0)) * 6)
    if stars is None:
        star_part = 0
    elif stars < DEFAULT_MIN_STARS_FOR_PR:
        star_part = 0
    elif stars < HIGH_VALUE_ALT_STARS:
        star_part = 8
    elif stars < 2000:
        star_part = 16
    else:
        star_part = 24
    lines = max(0, int(changed_lines or 0))
    if lines == 0:
        size_part = 0  # 没改动就没有可评审的价值
    elif lines <= 3:
        size_part = 12
    elif lines <= 10:
        size_part = 8
    elif lines <= 20:
        size_part = 4
    else:
        size_part = 0
    score = min(100, typo_part + file_part + star_part + size_part)
    grade = "A" if score >= 85 else "B" if score >= 60 else "C" if score >= 35 else "D"
    return {
        "value_score": score,
        "value_grade": grade,
        "breakdown": {
            "typos": typo_part, "files": file_part, "stars": star_part, "size": size_part,
        },
    }


# 排序时“查重干净度”按文件算：每个干净文件等于星标分档的一个台阶。
CLEAN_FILE_BONUS = 8

# 仓级战绩对排序的加权幅度。取值刻意保守：
# 合并过一次 +10% 抬升、每多一次 +5%（封顶 +30%）——足以让「有人要过」的仓
# 排到**同档**无战绩的仓前面，但压不过星标差两个数量级的优势，避免历史战绩把
# 排序变成大仓的自我强化。
_HISTORY_MERGE_BONUS = 0.10
_HISTORY_MERGE_BONUS_MAX = 0.30
_HISTORY_REJECT_PENALTY = 0.60


def history_factor(merged: int = 0, rejected: int = 0) -> float:
    """把仓级战绩折算成排序权重。无战绩 = 1.0（完全不影响排序）。

    - 只有「从没被合并过、却被拒过」的仓才乘 ``0.60`` 降权，整仓垫到同档最后；
    - 合并过且有被拒（文案/位置不对而非仓不对）按 ``1 + merge_bonus - 0.05`` 温和降；
    - 合并过且没被拒按 ``1 + merge_bonus`` 抬升，每多一次 +5%，封顶 1.30。
    """
    m = max(0, int(merged or 0))
    r = max(0, int(rejected or 0))
    if r and not m:
        return _HISTORY_REJECT_PENALTY
    if m and not r:
        return 1.0 + min(_HISTORY_MERGE_BONUS_MAX,
                         _HISTORY_MERGE_BONUS + 0.05 * (m - 1))
    if m and r:
        return 1.0 + min(_HISTORY_MERGE_BONUS_MAX,
                         _HISTORY_MERGE_BONUS + 0.05 * (m - 1)) - 0.05
    return 1.0


def _load_outcomes() -> Dict[str, Dict[str, int]]:
    """读仓级战绩；任何失败都按“没有战绩”处理（排序不能被账本拖挂）。"""
    try:
        from . import pr_memory

        return dict(pr_memory.outcome_by_repo() or {})
    except Exception as exc:  # pragma: no cover - 记忆损坏不应阻断排序
        logger.warning("读取仓级战绩失败，按无战绩排序: %s", exc)
        return {}


def rank_typo_candidates(
    candidates: List[Dict[str, Any]],
    *,
    outcomes: Optional[Dict[str, Dict[str, int]]] = None,
    auto_history: bool = True,
) -> List[Dict[str, Any]]:
    """给 typo 候选仓排序：星标 × 可达处数 × 查重干净度 × 仓级战绩，可解释、可单测。

    ``candidates`` 每项至少要有 ``repo`` / ``stars`` / ``estimated_typos``，
    可选 ``clean_files`` 与 ``owner_open_pr``（本账号已有开放 PR → 直接垫底）。

    score = (100*log10(1+stars) + 8*min(estimated_typos, 10) + 8*min(clean_files, 3))
            * history_factor
            - 100 若本账号已有开放 PR

    ``outcomes`` 是 ``{repo: {merged, rejected, pending}}``（见
    ``pr_memory.outcome_by_repo``）。不传且 ``auto_history`` 为真时自动从账本读；
    显式传空字典 = “没有任何战绩”，排序与不传之前完全一致（便于干跑对比）。
    被合并过的仓抬升、只被拒过的仓降权，两者幅度都小于一个星标量级，不会让
    战绩压过“这个仓值不值得提”。
    排序先按“本账号是否已有开放 PR”（有的整仓垫底，避免重复提），再按 ``rank_score``
    降序；同分保持传入顺序（稳定排序），便于上层按仓库名做确定性 tie-break。
    返回值**不修改入参**，每项新增 ``rank_score`` / ``value_score`` / ``value_grade``
    与 ``rank_reasons``（排序理由，写进账本供人工复核，含 ``history_factor``）。
    """
    import math

    if outcomes is None and auto_history:
        outcomes = _load_outcomes()
    history = outcomes or {}

    ranked: List[Dict[str, Any]] = []
    for raw in candidates:
        item = dict(raw)
        stars = item.get("stars")
        stars_i = int(stars) if isinstance(stars, int) else 0
        typos = max(0, int(item.get("estimated_typos") or 0))
        clean = max(0, int(item.get("clean_files") or 0))
        repo = str(item.get("repo") or "")
        record = history.get(repo) or {}
        merged = max(0, int(record.get("merged") or 0))
        rejected = max(0, int(record.get("rejected") or 0))
        factor = history_factor(merged, rejected)
        base = 100 * math.log10(1 + max(0, stars_i))
        value_part = base + 8 * min(typos, 10) + CLEAN_FILE_BONUS * min(clean, 3)
        score = value_part * factor
        if item.get("owner_open_pr"):
            score -= 100
        item["rank_score"] = round(score, 1)
        vs = value_score(
            typos_fixed=typos,
            files_changed=clean or int(item.get("files_changed") or 0),
            stars=stars_i if isinstance(stars, int) else None,
            changed_lines=typos,
        )
        item["value_score"] = vs["value_score"]
        item["value_grade"] = vs["value_grade"]
        item["rank_reasons"] = {
            "stars": stars_i, "estimated_typos": typos,
            "clean_files": clean, "owner_open_pr": bool(item.get("owner_open_pr")),
            "merged": merged, "rejected": rejected,
            "history_factor": round(factor, 4),
        }
        ranked.append(item)
    ranked.sort(key=lambda c: (c["rank_reasons"]["owner_open_pr"], -c["rank_score"]))
    return ranked


def _repo_gate_reason(repo: str) -> Optional[tuple]:
    """查 ``pr_memory`` 的仓库级拦截，返回 ``(code, reason)``；无拦截返回 None。

    记忆读取失败一律视为“无记忆”（查重是加固而不是单点，不能因为账本坏行
    把整条提交路径打挂）。
    """
    if not isinstance(repo, str) or "/" not in repo:
        return None
    try:
        from . import pr_memory

        reason = pr_memory.should_skip_repo(repo, create_pr=True)
    except Exception:  # pragma: no cover - 记忆损坏不应阻断提交路径
        return None
    if not reason:
        return None
    if "awaiting review" in reason:
        return TOO_MANY_PENDING, reason
    # 只有「永久拉黑 / 被要求停止」才是 BLOCKED_BY_MAINTAINER；被关过一次仍在
    # 30 天静默期的仍是 RECENTLY_REJECTED —— 前者是对方明确表态，后者只是冷却。
    if "blacklisted" in reason:
        return BLOCKED_BY_MAINTAINER, reason
    return RECENTLY_REJECTED, reason


def _scope_gate_reason(repo: str, *, login: Optional[str] = None) -> Optional[tuple]:
    """查「允不允许碰这个仓库」，返回 ``(code, reason)``。

    判据是 GitHub 的真实授权事实（**push 权限**，见 :mod:`contributable_repos`），
    不是「owner 名等于登录名」—— 后者在真实账号上只覆盖 7% 的可写仓（251/3578），
    是 2027-01-02 干跑 4 个候选全部 ``foreign_repo`` 的根因。

    仍然保留 2027-01-01 审计的底线：没有 push 权限的陌生仓默认拒绝、必须显式
    opt-in。判定拿不到依据时一律视为「不放行」（fail closed）——往陌生仓提交是
    不可逆的外向操作，宁可少提一条，也不能在身份/名单读取异常时漏出去。
    """
    try:
        from . import contributable_repos

        decision = contributable_repos.check_writable(repo, login=login)
    except Exception as exc:  # pragma: no cover - 判定异常时应拒绝而不是放行
        return FOREIGN_REPO, f"无法判定是否允许向该仓库提交：{exc}"
    if decision.allowed:
        return None
    # 用户级屏蔽有自己的一句话（「我自己屏蔽了这个仓」），不要压成 foreign_repo：
    # 两种拒绝的处置动作完全不同 —— 一个去改黑名单，一个去登记 opt-in。
    if decision.code == contributable_repos.BLOCKED_BY_USER:
        return BLOCKED_BY_USER, decision.reason
    return FOREIGN_REPO, decision.reason


def check_candidate(
    *,
    kind: str,
    repo: str,
    path: str = "",
    typos_fixed: int = 0,
    files_changed: int = 0,
    changed_lines: int = 0,
    stars: Optional[int] = None,
    title: str = "",
    body: str = "",
    max_changed_lines: int = DEFAULT_MAX_CHANGED_LINES,
    min_typos_for_pr: Optional[int] = None,
    min_stars_for_pr: Optional[int] = None,
    repo_gate: bool = False,
    contribution_login: Optional[str] = None,
) -> QualityVerdict:
    """对一次**尚未提交**的 PR 候选做静态校验（不查 GitHub，纯本地判定）。

    默认只做“这次改动本身值不值得提”。``repo_gate=True`` 时额外做两道仓库级判定：
``pr_memory.should_skip_repo``（拉黑 / 冷却 / 待评审堆积）与
``contribution_scope.check_contributable``（别人名下且未 opt-in 的仓库一律拒绝）。
前者是「这个仓库还愿不愿意收我们」，后者是「我们允不允许碰这个仓库」，都必须在
写 GitHub 之前拦住，任何新调用方都不该因为忘了单独调用而重开骚扰。
``contribution_login`` 可传入当前登录名以免每次判定都打一次 ``/user``。
    """
    thresholds = _load_pr_thresholds()
    min_items = max(1, int(min_typos_for_pr if min_typos_for_pr is not None
                           else thresholds["min_typos_for_pr"]))
    min_stars = max(0, int(min_stars_for_pr if min_stars_for_pr is not None
                           else thresholds["min_stars_for_pr"]))
    reasons: List[str] = []
    metrics = {
        "kind": kind, "repo": repo, "path": path,
        "typos_fixed": typos_fixed, "files_changed": files_changed,
        "changed_lines": changed_lines, "stars": stars,
    }
    metrics.update(value_score(typos_fixed=typos_fixed, files_changed=files_changed,
                               stars=stars, changed_lines=changed_lines))

    # 0. 仓库级拦截（能否碰这个仓库 / 拉黑 / 冷却 / 堆积），仅显式开启时生效
    gate_code = ""
    if repo_gate:
        scoped = _scope_gate_reason(repo, login=contribution_login)
        if scoped:
            gate_code, scope_reason = scoped
            reasons.append(scope_reason)
        gated = _repo_gate_reason(repo)
        if gated:
            memory_code, gate_reason = gated
            reasons.append(gate_reason)
            # 维护者说“别来了”优先于“我们本来就不该来”：
            # 前者是对方明确表态，报告出来更需要被看见。
            gate_code = memory_code or gate_code

    # 1. 改动太小；高星 + 2 处走替代通道
    if kind in {"typo", "typo_batch"}:
        if typos_fixed and not meets_bundle_threshold(typos_fixed, stars, min_items):
            reasons.append(
                f"only {typos_fixed} typo fix(es); a PR should bundle at least {min_items}"
            )
    if files_changed == 0:
        reasons.append("no files changed")
    if max_changed_lines and changed_lines > max_changed_lines:
        reasons.append(
            f"{changed_lines} changed lines exceeds the {max_changed_lines}-line review budget"
        )

    # 2. 可疑目标
    if path:
        base = path.rsplit("/", 1)[-1]
        if _URL_RE.search(path) or _WIN_PATH_RE.search(path):
            reasons.append(f"target path looks like a URL/absolute path: {path}")
        # VERSION / version.txt / CHANGELOG 等“发布标记”文件不该被拼写修复触碰。
        version_names = {"version", "version.txt", "changelog", "changelog.md",
                         "package-lock.json", "poetry.lock", "pipfile.lock"}
        if _VERSION_RE.match(base) or base.lower() in version_names:
            reasons.append(f"target file is a version/lock marker: {base}")
        if path.startswith(".") and "/" not in path:
            reasons.append(f"target is a dotfile: {path}")

    # 3. 低价值仓库
    if stars is not None and stars < min_stars:
        reasons.append(
            f"repository has {stars} stars (< {min_stars}); low visibility"
        )

    # 4. 文案像模板
    haystack = f"{title}\n{body}".lower()
    for marker in _BAD_COPY_MARKERS:
        if marker in haystack:
            reasons.append(f"PR copy contains a template/AI marker: {marker!r}")

    # 5. 文案骨架像模板（换词也挡）：与已知模板池比骨架，阈值 0.30 落在
    #    「同结构换词 0.43+」与「现场文案 0.12-」之间。
    similarity = template_similarity(body)
    if similarity:
        reasons.append(
            "PR copy repeats the template wording "
            f"(similarity {similarity['similarity']:.2f} >= {similarity['threshold']:.2f})"
        )
        metrics["template_similarity"] = similarity["similarity"]
        metrics["template_similarity_sample"] = similarity["sample"]
    elif body:
        metrics["template_similarity"] = 0.0

    # 6. 同一仓库里又发一份几乎逐字相同的说明：与上次正文比，阈值 0.75。
    past_bodies = _repo_past_bodies(repo)
    if body:
        # 无论过没过线都留一个数值：复盘时要能看出「差一点就被挡」还是「毫无关系」。
        metrics["repeat_body_similarity"] = max(
            (copy_similarity(body, sample) for sample in past_bodies), default=0.0
        )
    repeat = repeat_of_past_body(body, past_bodies)
    if repeat:
        reasons.append(
            "PR copy repeats this repository's previous pull request almost verbatim "
            f"(similarity {repeat['similarity']:.2f} >= {repeat['threshold']:.2f})"
        )
        metrics["repeat_body_similarity"] = repeat["similarity"]
        metrics["repeat_body_sample"] = repeat["sample"]

    code = _primary_code(reasons, kind)
    if gate_code:
        # 仓库级拦截优先：先别碰这个仓库，再看改动本身的问题。
        code = gate_code
    verdict = QualityVerdict(ok=not reasons, code=code, reasons=reasons, metrics=metrics)
    # 过闸与被挡都记：这是「过闸候选率」的分子与分母，也是判断闸门收放是否误杀的唯一凭据。
    _record_gate_outcome(verdict)
    return verdict


def _repo_past_bodies(repo: str, *, limit: int = 5) -> List[str]:
    """本仓过去提交过的 PR 正文（最近的在前），用作「是否又一次套模板」的对照。

    纯英文的仓库按模板池就能挡住；真正的复发往往是「同一个仓，上次也是这套说法」，
    而那种表述可能不在模板池里。读不到账本时返回空列表（判定退化，不阻断提交）。
    """
    if not isinstance(repo, str) or "/" not in repo:
        return []
    try:
        from . import pr_memory

        bodies = pr_memory.repo_memory(repo).get("past_bodies") or []
    except Exception:  # pragma: no cover - 账本损坏不应阻断提交路径
        return []
    return [b for b in bodies if isinstance(b, str)][:limit]


def _primary_code(reasons: List[str], kind: str) -> str:
    if not reasons:
        return ""
    joined = " ".join(reasons)
    if "typo fix" in joined or "no files changed" in joined:
        return TOO_SMALL
    if "URL/absolute path" in joined or "version/lock marker" in joined or "dotfile" in joined:
        return SUSPICIOUS_TARGET
    if "stars" in joined:
        return LOW_VALUE_REPO
    if "template/AI marker" in joined:
        return TEMPLATED_COPY
    if "template wording" in joined or "almost verbatim" in joined:
        return TEMPLATED_COPY
    if "review budget" in joined:
        return TOO_SMALL
    return TOO_SMALL


def check_file_diff(before: str, after: str) -> Dict[str, Any]:
    """对比修改前后的文件，统计改动行数并识别“改到标识符/URL”这类危险改动。"""
    if not isinstance(before, str) or not isinstance(after, str):
        return {"changed_lines": 0, "suspicious": [], "ok": False,
                "reason": "missing file content"}
    old_lines = before.splitlines()
    new_lines = after.splitlines()
    changed = sum(1 for a, b in zip(old_lines, new_lines) if a != b)
    changed += abs(len(old_lines) - len(new_lines))
    suspicious: List[str] = []
    for a, b in zip(old_lines, new_lines):
        if a == b:
            continue
        if _URL_RE.search(a) or _URL_RE.search(b):
            suspicious.append(f"line touches a URL: {a.strip()[:120]}")
        # 只有“整行像代码符号”（带下划线/调用的标识符）才算改到代码；普通文本不算。
        a_code = bool(_CODE_SYMBOL_RE.match(a.strip()))
        b_code = bool(_CODE_SYMBOL_RE.match(b.strip()))
        if a_code or b_code:
            suspicious.append(f"line looks like an identifier: {b.strip()[:120]}")
    return {"changed_lines": changed, "suspicious": suspicious, "ok": not suspicious}


def check_copy_template(title: str, body: str) -> Optional[str]:
    """文案里是否夹带模板/AI 痕迹；有则返回命中的标记。

    关键词命中返回标记本身；没有关键词但与已知模板**骨架**高度重合时返回
    ``"template wording"``（调用方拿它做统一文案，不需要知道具体阈值）。
    """
    haystack = f"{title}\n{body}".lower()
    for marker in _BAD_COPY_MARKERS:
        if marker in haystack:
            return marker
    if template_similarity(body):
        return "template wording"
    return None


__all__ = [
    "QualityVerdict",
    "check_candidate",
    "check_file_diff",
    "check_copy_template",
    "copy_similarity",
    "template_similarity",
    "repeat_of_past_body",
    "TEMPLATE_SIMILARITY_THRESHOLD",
    "REPEAT_BODY_SIMILARITY_THRESHOLD",
    "TEMPLATE_SIMILARITY_MIN_CHARS",
    "value_score",
    "meets_bundle_threshold",
    "rank_typo_candidates",
    "history_factor",
    "CLEAN_FILE_BONUS",
    "TOO_SMALL",
    "SUSPICIOUS_TARGET",
    "LOW_VALUE_REPO",
    "DUPLICATE",
    "TEMPLATED_COPY",
    "RECENTLY_REJECTED",
    "TOO_MANY_PENDING",
    "FOREIGN_REPO",
    "BLOCKED_BY_USER",
    "BLOCKED_BY_MAINTAINER",
    "DEFAULT_MIN_TYPOS_FOR_PR",
    "DEFAULT_MIN_STARS_FOR_PR",
    "DEFAULT_MAX_CHANGED_LINES",
    "HIGH_VALUE_ALT_STARS",
    "HIGH_VALUE_ALT_TYPOS",
    "GATE_LOG_PATH",
    "GATE_LOG_ENABLED",
    "gate_log_summary",
]
