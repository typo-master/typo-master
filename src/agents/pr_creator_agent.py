"""
PR Creator Agent - Creates pull requests for typo fixes

This agent is responsible for creating pull requests for typo fixes.
"""

import asyncio
from typing import Any, Dict, List, Optional

from ..agent_framework.base_agent import BaseAgent, AgentConfig
from ..agent_framework.tool_system import ToolRegistry
from ..agent_framework.logger import get_logger

logger = get_logger(__name__)


class PRCreatorAgent(BaseAgent):
    """
    Agent for creating pull requests
    
    Responsibilities:
    - Create pull requests
    - Generate PR descriptions
    - Validate PRs
    - Track PR status
    """
    
    def __init__(self, github_token: Optional[str] = None, llm_client: Optional[Any] = None):
        """
        Initialize PR creator agent

        Args:
            github_token: GitHub API token
            llm_client: 可选 LLM 客户端；有则按仓库语言实时生成 PR 文案
        """
        config = AgentConfig(
            name="PRCreatorAgent",
            version="1.0.0",
            description="Creates pull requests for typo fixes",
            max_retries=3,
            timeout=300.0,
        )

        super().__init__(config)
        self.github_token = github_token
        self.llm_client = llm_client
    
    async def on_initialize(self) -> None:
        """Initialize agent and register tools"""
        from ..tools.pr_tools import (
            create_pr,
            generate_pr_title,
            generate_pr_body,
            prepare_pr,
            validate_pr,
        )
        from ..tools.git_tools import (
            git_get_current_branch,
            git_push,
        )
        from ..tools.github_tools import get_default_branch
        
        self.tool_registry.register(create_pr)
        self.tool_registry.register(generate_pr_title)
        self.tool_registry.register(generate_pr_body)
        self.tool_registry.register(prepare_pr)
        self.tool_registry.register(validate_pr)
        self.tool_registry.register(git_get_current_branch)
        self.tool_registry.register(git_push)
        self.tool_registry.register(get_default_branch)
        
        logger.info("PR creator agent initialized")
    
    async def on_start(self) -> None:
        """Called when agent starts"""
        logger.info("PR creator agent started")
    
    async def on_stop(self) -> None:
        """Called when agent stops"""
        logger.info("PR creator agent stopped")
    
    async def on_pause(self) -> None:
        """Called when agent is paused"""
        logger.info("PR creator agent paused")
    
    async def on_resume(self) -> None:
        """Called when agent resumes"""
        logger.info("PR creator agent resumed")
    
    async def process_task(self, task: Any) -> Any:
        """
        Process a PR creation task
        
        Args:
            task: Task to process
            
        Returns:
            Task result
        """
        task_type = task.get("type")
        
        if task_type == "create_pr":
            return await self._create_pr(task)
        elif task_type == "prepare_pr":
            return await self._prepare_pr(task)
        elif task_type == "validate_pr":
            return await self._validate_pr(task)
        else:
            logger.warning(f"Unknown task type: {task_type}")
            return {"error": f"Unknown task type: {task_type}"}
    
    async def _create_pr(self, task: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create a pull request
        
        Args:
            task: Task parameters
            
        Returns:
            PR creation result
        """
        owner = task.get("owner")
        repo = task.get("repo")
        changes = task.get("changes", [])
        
        if not owner or not repo:
            return {"error": "owner and repo are required"}
        
        logger.info(f"Creating PR for {owner}/{repo}")
        
        # Get current branch
        branch_result = await self.tool_registry.invoke(
            "git_get_current_branch",
            repo_path=task.get("repo_path"),
        )
        
        if not branch_result.success:
            return {"error": "Failed to get current branch"}
        
        current_branch = branch_result.data
        
        # Get default branch
        default_branch_result = await self.tool_registry.invoke(
            "get_default_branch",
            owner=owner,
            repo=repo,
            token=self.github_token,
        )
        
        if not default_branch_result.success:
            return {"error": "Failed to get default branch"}
        
        default_branch = default_branch_result.data
        
        # Generate PR title and body: 按仓库语言 + 实际改动实时生成，
        # 不再使用固定的英文模板；LLM 不可用时由 PRContentWriter 退回对应语言模板。
        title, body, language, content_source = await self._generate_pr_text(
            owner, repo, changes, details_extra=task.get("pr_description", "")
        )

        if not title or not body:
            return {"error": "Failed to generate PR content"}
        
        # Validate PR
        validation_result = await self.tool_registry.invoke(
            "validate_pr",
            title=title,
            body=body,
            changes=changes,
        )
        
        if not validation_result.success:
            return {"error": "PR validation failed", "errors": validation_result.data.get("errors", []) if validation_result.data else []}
        
        # Push changes
        push_result = await self.tool_registry.invoke(
            "git_push",
            repo_path=task.get("repo_path"),
            remote="origin",
            branch=current_branch,
        )
        
        if not push_result.success:
            return {"error": "Failed to push changes"}
        
        # Create PR
        pr_result = await self.tool_registry.invoke(
            "create_pr",
            owner=owner,
            repo=repo,
            title=title,
            head=current_branch,
            base=default_branch,
            body=body,
            token=self.github_token,
        )
        
        if not pr_result.success:
            return {"error": "Failed to create PR"}
        
        pr_data = pr_result.data
        
        logger.info(f"Created PR #{pr_data.get('pr_number')}: {pr_data.get('url')}")
        
        return {
            "success": True,
            "pr_number": pr_data.get("pr_number"),
            "pr_url": pr_data.get("url"),
            "title": title,
            "body": body,
            "pr_language": language,
            "pr_content_source": content_source,
            "changes": changes,
        }

    async def _generate_pr_text(
        self,
        owner: str,
        repo: str,
        changes: List[Dict[str, Any]],
        details_extra: str = "",
    ) -> tuple:
        """按仓库语言实时生成 PR 标题和正文，失败时退回对应语言模板。"""
        from ..web3_typo_hunter.core.github_client import GitHubClient
        from ..web3_typo_hunter.core.pr_writer import PRContentWriter

        files = [c.get("file", "") for c in changes if c.get("file")]
        details = "\n".join(
            f"- `{c.get('file')}`: {c.get('typos', 0)} typo(s) corrected"
            for c in changes
            if c.get("file")
        )
        if details_extra:
            details = (details + "\n" + details_extra).strip()
        writer = PRContentWriter(GitHubClient(token=self.github_token), self.llm_client)

        loop = asyncio.get_event_loop()
        content = await loop.run_in_executor(
            None,
            lambda: writer.generate(
                owner=owner,
                repo=repo,
                path=files[0] if files else "",
                kind="typo_batch",
                files=files,
                details=details,
            ),
        )
        return content.title, content.body, content.language, content.generated_by

    async def _prepare_pr(self, task: Dict[str, Any]) -> Dict[str, Any]:
        """
        Prepare PR components
        
        Args:
            task: Task parameters
            
        Returns:
            PR preparation result
        """
        owner = task.get("owner")
        repo = task.get("repo")
        changes = task.get("changes", [])
        
        logger.info(f"Preparing PR for {owner}/{repo}")
        
        title, body, _, _ = await self._generate_pr_text(owner, repo, changes)

        # Validate PR
        validation_result = await self.tool_registry.invoke(
            "validate_pr",
            title=title,
            body=body,
            changes=changes,
        )

        return {
            "title": title,
            "body": body,
            "valid": validation_result.success,
            "errors": validation_result.data.get("errors", []) if validation_result.data else [],
        }
    
    async def _validate_pr(self, task: Dict[str, Any]) -> Dict[str, Any]:
        """
        Validate a pull request
        
        Args:
            task: Task parameters
            
        Returns:
            Validation result
        """
        title = task.get("title", "")
        body = task.get("body", "")
        changes = task.get("changes", [])
        
        validation_result = await self.tool_registry.invoke(
            "validate_pr",
            title=title,
            body=body,
            changes=changes,
        )
        
        return {
            "success": validation_result.success,
            "valid": validation_result.data.get("valid", False) if validation_result.data else False,
            "errors": validation_result.data.get("errors", []) if validation_result.data else [],
        }
