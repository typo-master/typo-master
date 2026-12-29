"""Goal-level GitHub planning.

This module deliberately stops at a reviewed plan.  It turns a natural-language
goal into search criteria, discovers candidate repositories, and looks for
issues/PRs that match the goal.  Code changes and PR creation remain separate
explicit actions.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from .github_client import GitHubClient


class GoalPlanner:
    """Translate a user goal into an evidence-backed GitHub work plan."""

    _STOP_WORDS = {
        "the", "and", "for", "with", "from", "find", "look", "project",
        "projects", "github", "的", "找", "对应", "项目", "我们", "希望", "能够",
    }

    def __init__(self, github_client: Optional[GitHubClient] = None, llm_client: Any = None):
        self.github = github_client or GitHubClient()
        self.llm = llm_client

    def build_strategy(self, goal: str, limit: int = 5, min_stars: int = 0) -> Dict[str, Any]:
        text = (goal or "").strip()
        if not text:
            raise ValueError("goal is required")
        try:
            normalized_limit = max(1, min(int(limit), 20))
            normalized_min_stars = max(0, int(min_stars))
        except (TypeError, ValueError) as exc:
            raise ValueError("limit and min_stars must be integers") from exc
        lower = text.lower()
        tokens = [
            token for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,}|[\u4e00-\u9fff]{2,}", text)
            if token.lower() not in self._STOP_WORDS
        ]
        # Search terms are intentionally bounded: raw prose makes GitHub search
        # noisy and can accidentally turn user text into unsupported qualifiers.
        keywords = tokens[:8] or ["open source"]
        query = " ".join(keywords)
        qualifiers = [f"stars:>={normalized_min_stars}"] if normalized_min_stars else []
        if any(word in lower for word in ("web3", "blockchain", "ethereum", "solidity", "defi")):
            qualifiers.append("topic:web3")
        intent = []
        if any(word in lower for word in ("漏洞", "安全", "vulnerability", "security", "cve")):
            intent.append("security")
        if any(word in lower for word in ("bug", "错误", "问题", "issue", "缺陷")):
            intent.append("bug")
        if any(word in lower for word in ("pr", "pull request", "贡献", "修复")):
            intent.append("contribution")
        if not intent:
            intent.append("general_contribution")
        return {
            "goal": text,
            "intent": intent,
            "keywords": keywords,
            "repository_query": " ".join([query, *qualifiers]).strip(),
            "limit": normalized_limit,
            "min_stars": normalized_min_stars,
            "steps": [
                "search_repositories",
                "rank_repository_candidates",
                "inspect_open_issues_and_pull_requests",
                "request_user_confirmation_before_execution",
            ],
        }

    def _llm_strategy(self, fallback: Dict[str, Any]) -> Dict[str, Any]:
        if not self.llm or not getattr(self.llm, "is_enabled", False):
            return fallback
        try:
            result = self.llm.generate_goal_strategy(
                fallback["goal"], fallback["limit"], fallback["min_stars"]
            )
            raw = result.get("strategy") if isinstance(result, dict) and result.get("success") else None
            if not isinstance(raw, dict):
                return fallback
            subgoals = []
            for item in raw.get("subgoals", [])[:4] if isinstance(raw.get("subgoals"), list) else []:
                if not isinstance(item, dict):
                    continue
                intent = str(item.get("intent", "general")).lower()
                if intent not in {"security", "bug", "contribution", "general"}:
                    intent = "general"
                def queries(name: str) -> List[str]:
                    values = item.get(name, [])
                    if not isinstance(values, list):
                        return []
                    return [str(value).strip()[:160] for value in values[:3]
                            if isinstance(value, (str, int)) and str(value).strip()]
                subgoals.append({
                    "name": str(item.get("name", "Research"))[:120],
                    "intent": intent,
                    "repository_queries": queries("repository_queries"),
                    "issue_queries": queries("issue_queries"),
                    "pr_queries": queries("pr_queries"),
                    "priority": item.get("priority", 99),
                })
            repository_queries = []
            for subgoal in subgoals:
                repository_queries.extend(subgoal["repository_queries"])
            if not subgoals or not repository_queries:
                return fallback
            keywords = raw.get("keywords", fallback["keywords"])
            if not isinstance(keywords, list):
                keywords = fallback["keywords"]
            strategy = dict(fallback)
            strategy.update({
                "summary": str(raw.get("summary", ""))[:500],
                "subgoals": subgoals,
                "keywords": [str(value)[:80] for value in keywords[:12] if str(value).strip()],
                "constraints": [str(value)[:160] for value in raw.get("constraints", [])[:8]] if isinstance(raw.get("constraints"), list) else [],
                "repository_queries": repository_queries[:8],
                "llm_planned": True,
            })
            # LLM queries are advisory; enforce the caller's explicit star
            # constraint regardless of what the model omitted.
            if strategy["min_stars"]:
                qualifier = f"stars:>={strategy['min_stars']}"
                strategy["repository_queries"] = [
                    query if "stars:" in query.lower() else f"{query} {qualifier}"
                    for query in strategy["repository_queries"]
                ]
                repository_queries = strategy["repository_queries"]
            # Keep the legacy field useful to callers that display it.
            strategy["repository_query"] = strategy["repository_queries"][0]
            return strategy
        except Exception:
            return fallback

    def plan(self, goal: str, limit: int = 5, min_stars: int = 0) -> Dict[str, Any]:
        fallback = self.build_strategy(goal, limit=limit, min_stars=min_stars)
        strategy = self._llm_strategy(fallback)
        queries = strategy.get("repository_queries") or [strategy["repository_query"]]
        repos_by_name: Dict[str, Dict[str, Any]] = {}
        for query in queries[:8]:
            try:
                result = self.github.search_repositories(
                    query, sort="stars", order="desc", per_page=strategy["limit"]
                )
            except Exception:
                result = {}
            for repo in (result or {}).get("items", [])[: strategy["limit"]]:
                full_name = repo.get("full_name", "")
                if "/" in full_name:
                    repos_by_name.setdefault(full_name, repo)
        candidates: List[Dict[str, Any]] = []
        subgoals = strategy.get("subgoals", [])
        # LLM subgoals are the more specific interpretation of the user's
        # request. Keep the rule-based intent as a safe baseline, then merge
        # validated subgoal intents into the ranking signals.
        intents = list(strategy["intent"])
        for subgoal in subgoals:
            intent = subgoal.get("intent") if isinstance(subgoal, dict) else None
            if intent and intent not in intents:
                intents.append(intent)
        issue_queries = [
            query for subgoal in subgoals if isinstance(subgoal, dict)
            for query in subgoal.get("issue_queries", [])
        ]
        pr_queries = [
            query for subgoal in subgoals if isinstance(subgoal, dict)
            for query in subgoal.get("pr_queries", [])
        ]
        # Rule-based plans still get useful issue/PR search terms. LLM plans
        # replace these with the more precise per-subgoal queries while the
        # top-level keywords remain useful as a secondary ranking signal.
        issue_search_queries = issue_queries or strategy.get("keywords", [])
        pr_search_queries = pr_queries or strategy.get("keywords", [])
        issue_keywords = strategy.get("keywords", []) + issue_queries
        pr_keywords = strategy.get("keywords", []) + pr_queries
        can_search_work_items = callable(getattr(self.github, "search_issues", None))
        for repo in list(repos_by_name.values())[: strategy["limit"]]:
            full_name = repo.get("full_name", "")
            if "/" not in full_name:
                continue
            owner, name = full_name.split("/", 1)
            # A deleted/private/rate-limited repository should not hide useful
            # results from the remaining candidates.
            if can_search_work_items:
                issues = self._search_work_items(full_name, issue_search_queries, is_pr=False)
                prs = self._search_work_items(full_name, pr_search_queries, is_pr=True)
            else:
                # Compatibility fallback for older GitHub clients and small
                # test doubles. Production GitHubClient uses search/issues.
                try:
                    issues = self.github.get_issues(owner, name, state="open", per_page=30)
                except Exception:
                    issues = []
                try:
                    prs = self.github.get_pull_requests(owner, name, state="open", per_page=30)
                except Exception:
                    prs = []
                if not isinstance(prs, list):
                    prs = []
            candidates.append({
                "repository": full_name,
                "url": repo.get("html_url"),
                "description": repo.get("description"),
                "stars": repo.get("stargazers_count", 0),
                "language": repo.get("language"),
                "issues": self._rank_work_items(issues, intents, issue_keywords),
                "pull_requests": self._rank_work_items(prs, ["contribution", *intents], pr_keywords),
                "work_item_search": {
                    "issues": issue_search_queries[:3],
                    "pull_requests": pr_search_queries[:3],
                },
            })
        return {
            "success": True,
            "mode": "goal_planning",
            "strategy": strategy,
            "candidates": candidates,
            "total_candidates": len(candidates),
            "requires_confirmation": True,
        }

    def _search_work_items(
        self, repository: str, queries: List[str], is_pr: bool = False
    ) -> List[Dict[str, Any]]:
        """Search matching open issues or PRs for one candidate repository."""
        found: Dict[int, Dict[str, Any]] = {}
        qualifier = "is:pr" if is_pr else "is:issue"
        for text in queries[:3]:
            query = f"{text} repo:{repository} is:open {qualifier}".strip()
            try:
                result = self.github.search_issues(query, sort="updated", order="desc", per_page=30)
            except Exception:
                continue
            for item in (result or {}).get("items", [])[:30]:
                if not isinstance(item, dict) or not isinstance(item.get("number"), int):
                    continue
                is_pull_request = bool(item.get("pull_request"))
                if is_pull_request != is_pr:
                    continue
                found.setdefault(item["number"], item)
        return list(found.values())

    @staticmethod
    def _rank_work_items(items: List[Dict[str, Any]], intents: List[str], keywords: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        terms = " ".join(intents).lower()
        ranked = []
        for item in items or []:
            text = f"{item.get('title', '')} {item.get('body', '')}".lower()
            labels = [label.get("name", "") for label in item.get("labels", [])]
            score = sum(2 for word in ("bug", "security", "vulnerability", "cve", "help wanted", "good first issue") if word in text or any(word in label.lower() for label in labels))
            score += sum(1 for keyword in (keywords or []) if str(keyword).lower() in text)
            if "contribution" in intents and item.get("html_url"):
                score += 1
            ranked.append({"number": item.get("number"), "title": item.get("title"), "url": item.get("html_url"), "labels": labels, "score": score})
        return sorted(ranked, key=lambda value: value["score"], reverse=True)[:10]
