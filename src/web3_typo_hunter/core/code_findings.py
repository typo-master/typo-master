"""
Code Findings — 面向“值得提 PR 的 bug / 安全漏洞”的轻量扫描与单行修复。

与 ``src/tools/bug_tools.py`` 的区别：
- bug_tools 是 AST 级的深度检查，只在 agent 流水线（需要 clone）里用；
- 这里是为 autopilot 的“代码搜索 → 单文件修复 → 提 PR”链路准备的**行级、
  低误报**规则，不需要 clone，命中一个明确改动就能提交。

设计原则（宁缺毋滥，避免骚扰维护者）：
1. 只收「改一处就能修好、且改完不会改变行为」的缺陷，例如把裸 ``except``
   换成 ``except Exception``、把 ``eval()`` 标记出来（仅报告不自动改）、
   硬编码密钥泄露（报告，交给人工）。
2. 每条修复都必须能被代码复核：给出 ``before``/``after`` 的完整行。
3. 默认只**报告**严重问题（``report_only``），只有明确、可机械替换的才
   允许自动改，避免把猜测写进别人的代码。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Pattern


@dataclass(frozen=True)
class CodeFindingRule:
    """一条可搜索、可判定的代码缺陷规则。"""

    rule_id: str
    kind: str  # "bug" | "security"
    severity: str  # critical | high | medium | low
    description: str
    # 在文件内容里定位问题行的正则（会同时用于代码搜索与本地判定）
    locate: Pattern[str]
    # 能否机械修复；True 时才允许自动改并提 PR
    auto_fixable: bool = False
    # 修复方案：给一个 (old_sub, new_sub) 的行内替换；None 表示只报告
    replace: Optional[tuple] = None


def _rx(pattern: str, flags: int = re.IGNORECASE) -> Pattern[str]:
    return re.compile(pattern, flags)


# 规则集：明确、低误报、可复核。
RULES: tuple[CodeFindingRule, ...] = (
    CodeFindingRule(
        rule_id="bare-except",
        kind="bug",
        severity="medium",
        description="Bare `except:` swallows KeyboardInterrupt/SystemExit and hides bugs",
        locate=_rx(r"^\s*except\s*:\s*$"),
        auto_fixable=True,
        replace=("except:", "except Exception:"),
    ),
    CodeFindingRule(
        rule_id="mutable-default-arg",
        kind="bug",
        severity="medium",
        description="Mutable default argument (list/dict/set) is shared across calls",
        locate=_rx(r"def\s+\w+\s*\([^)]*=\s*(?:\[\]|\{\}|set\(\))"),
        auto_fixable=False,
    ),
    CodeFindingRule(
        rule_id="eval-use",
        kind="security",
        severity="high",
        description="`eval()` executes arbitrary code; prefer a safe parser",
        locate=_rx(r"\beval\s*\("),
        auto_fixable=False,
    ),
    CodeFindingRule(
        rule_id="exec-use",
        kind="security",
        severity="high",
        description="`exec()` executes arbitrary code",
        locate=_rx(r"\bexec\s*\("),
        auto_fixable=False,
    ),
    CodeFindingRule(
        rule_id="shell-true",
        kind="security",
        severity="high",
        description="`shell=True` with unsanitized input risks command injection",
        locate=_rx(r"\bshell\s*=\s*True\b"),
        auto_fixable=False,
    ),
    CodeFindingRule(
        rule_id="weak-hash-md5",
        kind="security",
        severity="medium",
        description="MD5 is cryptographically broken for security use",
        locate=_rx(r"\bhashlib\.md5\s*\(|\bmd5\s*\("),
        auto_fixable=False,
    ),
    CodeFindingRule(
        rule_id="weak-hash-sha1",
        kind="security",
        severity="medium",
        description="SHA1 is cryptographically broken for security use",
        locate=_rx(r"\bhashlib\.sha1\s*\(|\bsha1\s*\("),
        auto_fixable=False,
    ),
    CodeFindingRule(
        rule_id="hardcoded-key",
        kind="security",
        severity="critical",
        description="Hardcoded credential or API key in source",
        locate=_rx(r"(?:api[_-]?key|secret|token|password)\s*[:=]\s*['\"][A-Za-z0-9_\-]{16,}['\"]"),
        auto_fixable=False,
    ),
    CodeFindingRule(
        rule_id="requests-verify-false",
        kind="security",
        severity="high",
        description="`verify=False` disables TLS certificate verification",
        locate=_rx(r"\bverify\s*=\s*False\b"),
        auto_fixable=False,
    ),
)

RULES_BY_ID: Dict[str, CodeFindingRule] = {r.rule_id: r for r in RULES}


def rules_for(kind: str) -> List[CodeFindingRule]:
    return [r for r in RULES if r.kind == kind]


def scan_content(content: str, kind: str) -> List[Dict[str, Any]]:
    """在文件内容里按规则找问题行，返回 {rule_id, kind, severity, line, code}。"""
    if not isinstance(content, str) or not content:
        return []
    findings: List[Dict[str, Any]] = []
    for line_no, line in enumerate(content.splitlines(), start=1):
        for rule in rules_for(kind):
            if rule.locate.search(line):
                findings.append({
                    "rule_id": rule.rule_id,
                    "kind": rule.kind,
                    "severity": rule.severity,
                    "description": rule.description,
                    "line": line_no,
                    "code": line.strip()[:200],
                    "auto_fixable": rule.auto_fixable,
                })
    return findings


def fix_content(content: str, rule_id: str) -> Optional[Dict[str, Any]]:
    """按一条 auto_fixable 规则做行内替换，返回修复结果；不可修返回 None。"""
    rule = RULES_BY_ID.get(rule_id)
    if rule is None or not rule.auto_fixable or not rule.replace:
        return None
    old, new = rule.replace
    if old not in content:
        return None
    fixed = content.replace(old, new)
    if fixed == content:
        return None
    return {
        "rule_id": rule.rule_id,
        "before": old,
        "after": new,
        "description": rule.description,
    }


def fixable_rule_ids(kind: str) -> List[str]:
    """该维度下允许自动修复的规则。"""
    return [r.rule_id for r in rules_for(kind) if r.auto_fixable]


def report_only_rule_ids(kind: str) -> List[str]:
    """该维度下只报告（不自动改）的规则。"""
    return [r.rule_id for r in rules_for(kind) if not r.auto_fixable]


def search_queries(kind: str) -> List[str]:
    """把**可自动修复**的规则翻译成 GitHub 代码搜索查询。

    只搜索 ``auto_fixable`` 规则：报告类问题（eval/shell=True/硬编码密钥）
    动辄命中成千上万个文件，且不能机械修复，不适合自动提 PR。
    """
    queries: List[str] = []
    for rule in rules_for(kind):
        if not rule.auto_fixable:
            continue
        needle = _search_literal(rule.rule_id)
        if needle:
            queries.append(f"{needle} in:file extension:py")
    return queries


_LITERALS = {
    "bare-except": "except:",
    "mutable-default-arg": "def",
    "eval-use": "eval(",
    "exec-use": "exec(",
    "shell-true": "shell=True",
    "weak-hash-md5": "md5(",
    "weak-hash-sha1": "sha1(",
    "hardcoded-key": "api_key",
    "requests-verify-false": "verify=False",
}


def _search_literal(rule_id: str) -> Optional[str]:
    return _LITERALS.get(rule_id)


__all__ = [
    "CodeFindingRule",
    "RULES",
    "rules_for",
    "scan_content",
    "fix_content",
    "search_queries",
    "fixable_rule_ids",
    "report_only_rule_ids",
]
