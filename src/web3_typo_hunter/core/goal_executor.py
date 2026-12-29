"""Execute user-confirmed GitHub issues and pull requests safely."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

from .github_client import GitHubClient
from .pr_submitter import PRSubmitter
from .pr_writer import PRContentWriter
from .repo_workspace import RepoWorkspaceManager, Workspace


_ALLOWED_TEST_PREFIXES = (
    ("pytest",), ("python", "-m", "pytest"), ("npm", "test"),
    ("npm", "run", "test"), ("go", "test"), ("cargo", "test"),
)
_MAX_CONTEXT = 300 * 1024
_MAX_FILE_CONTEXT = 100 * 1024
_MAX_FILES = 20
_MAX_CHANGE_BYTES = 500 * 1024
_MAX_OUTPUT = 12_000


class GoalWorkItemExecutor:
    def __init__(self, github: GitHubClient, llm_client: Any = None,
                 workspace_manager: Optional[RepoWorkspaceManager] = None,
                 pr_submitter: Optional[PRSubmitter] = None):
        self.github = github
        self.llm_client = llm_client
        self.workspace = workspace_manager or RepoWorkspaceManager(github)
        self.prs = pr_submitter or PRSubmitter(github, self.workspace)

    async def execute(self, owner: str, repo: str, work_item_type: str,
                      work_item_number: int, action: str = "analyze",
                      create_pr: bool = False) -> Dict[str, Any]:
        if work_item_type == "issue":
            if action not in {"analyze", "fix", "create_pr"}:
                return {"success": False, "error": "unsupported issue action"}
            if action == "create_pr" and not create_pr:
                return {"success": False, "error": "action=create_pr requires create_pr=true"}
            if create_pr and action != "create_pr":
                return {"success": False, "error": "create_pr requires action=create_pr"}
            return await self._issue(owner, repo, work_item_number, action, create_pr)
        if work_item_type == "pull_request":
            if action != "analyze" or create_pr:
                return {"success": False, "error": "pull request mutation is not supported"}
            return await self._analyze_pull_request(owner, repo, work_item_number, action)
        return {"success": False, "error": "unsupported goal work item type"}

    async def _issue(self, owner: str, repo: str, number: int,
                     action: str, create_pr: bool) -> Dict[str, Any]:
        # Fail closed before making any repository request when the injected
        # client cannot perform the requested mutation.  This also keeps the
        # read-only test doubles and production behavior deterministic.
        if action != "analyze" and (self.llm_client is None or
                                    not hasattr(self.llm_client, "generate_issue_fix_plan")):
            return {"success": False, "error": "LLM fix planner is unavailable",
                    "work_item_type": "issue", "issue_number": number}
        issue = await asyncio.to_thread(self.github.get_issue, owner, repo, number)
        if not isinstance(issue, dict) or issue.get("message"):
            return {"success": False, "error": "unable to fetch issue", "issue_number": number}
        labels = [x.get("name", "") for x in issue.get("labels", []) if isinstance(x, dict)]
        base = {"work_item_type": "issue", "issue_number": number,
                "issue": {"title": issue.get("title", ""), "url": issue.get("html_url", ""),
                          "state": issue.get("state", ""), "labels": labels,
                          "body": issue.get("body", "") or ""}, "action": action}
        if action == "analyze":
            analysis = await self.llm_client.analyze_issue(
                title=str(issue.get("title", "")), body=str(issue.get("body", "") or ""), labels=labels
            ) if self.llm_client else {}
            return {"success": True, **base, "analysis": analysis,
                    "mutation": {"performed": False, "reason": "analysis only"}}
        return await self._fix_issue(owner, repo, number, issue, labels, base, create_pr)

    async def _fix_issue(self, owner: str, repo: str, number: int, issue: dict,
                         labels: list, base: dict, create_pr: bool) -> Dict[str, Any]:
        ws: Optional[Workspace] = None
        try:
            ws = await asyncio.to_thread(self.workspace.prepare, owner, repo,
                                         f"fix/issue-{number}")
            context = await asyncio.to_thread(self._repository_context, ws.local_path)
            planned = await asyncio.to_thread(
                self.llm_client.generate_issue_fix_plan,
                str(issue.get("title", "")), str(issue.get("body", "") or ""), labels, context)
            if not isinstance(planned, dict) or not planned.get("success"):
                return {"success": False, **base, "error": "unable to generate fix plan"}
            plan = planned.get("plan")
            files = self._validate_plan(plan, ws.local_path)
            for path, content in files.items():
                self.workspace.write_file(ws, path, content)
            tests = await asyncio.to_thread(self._run_tests, plan.get("tests_to_run", []), ws.local_path)
            result = {"success": bool(tests["passed"]), **base, "plan": self._safe_plan(plan),
                      "changed_files": list(files), "tests": tests,
                      "mutation": {"performed": True, "committed": False, "pr_created": False}}
            if not tests["passed"]:
                result["error"] = "tests failed"
                return result
            if not create_pr:
                return result
            content = await asyncio.to_thread(
                PRContentWriter(self.github, self.llm_client).generate,
                owner=owner,
                repo=repo,
                path=next(iter(files), ""),
                kind="issue_fix",
                issue={"number": number, "title": str(issue.get("title", "")),
                       "body": str(issue.get("body") or "")},
                files=list(files),
                details=str(plan.get("summary", "")),
            )
            title, body = content.title, content.body
            submission = await asyncio.to_thread(self.prs.submit, ws, list(files), title, body,
                                                  title, True)
            ws = None  # submitter owns cleanup
            result["mutation"].update({"committed": submission.success, "pr_created": submission.success})
            result["pr"] = {"url": submission.pr_url, "number": submission.pr_number}
            if not submission.success:
                result["success"] = False
                result["error"] = submission.message or "PR submission failed"
            return result
        except ValueError as exc:
            return {"success": False, **base, "error": str(exc)}
        except Exception:
            return {"success": False, **base, "error": "issue fix execution failed"}
        finally:
            if ws is not None:
                await asyncio.to_thread(self.workspace.cleanup, ws)

    @staticmethod
    def _repository_context(root: str) -> str:
        proc = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True,
                              text=False, timeout=30, check=True)
        out, total = [], 0
        for raw in proc.stdout.split(b"\0"):
            if not raw:
                continue
            rel = raw.decode("utf-8", "strict")
            path = Path(root, rel)
            if not path.is_file() or path.stat().st_size > _MAX_FILE_CONTEXT:
                continue
            data = path.read_bytes()
            if total + len(data) > _MAX_CONTEXT:
                break
            out.append(f"\n--- {rel} ---\n{data.decode('utf-8', 'replace')}")
            total += len(data)
        return "".join(out)

    @staticmethod
    def _validate_plan(plan: Any, root: str) -> Dict[str, str]:
        if not isinstance(plan, dict) or not isinstance(plan.get("files"), list):
            raise ValueError("invalid fix plan")
        if not plan["files"] or len(plan["files"]) > _MAX_FILES:
            raise ValueError("fix plan has an invalid file count")
        result, total = {}, 0
        root_path = Path(root).resolve()
        for item in plan["files"]:
            if not isinstance(item, dict) or item.get("operation") not in {"modify", "add"}:
                raise ValueError("invalid file operation")
            rel = item.get("path")
            content = item.get("content")
            if not isinstance(rel, str) or not isinstance(content, str) or not rel or os.path.isabs(rel):
                raise ValueError("invalid file path or content")
            path = Path(rel)
            if ".git" in path.parts or ".." in path.parts:
                raise ValueError("unsafe file path")
            target = (root_path / path).resolve()
            if root_path not in target.parents:
                raise ValueError("file path escapes workspace")
            size = len(content.encode("utf-8"))
            if size > _MAX_FILE_CONTEXT or total + size > _MAX_CHANGE_BYTES:
                raise ValueError("fix content is too large")
            if rel in result:
                raise ValueError("duplicate file path")
            result[rel] = content
            total += size
        return result

    @staticmethod
    def _run_tests(commands: Any, cwd: str) -> Dict[str, Any]:
        if not isinstance(commands, list) or not commands:
            return {"passed": False, "results": [], "error": "no allowed tests supplied"}
        results = []
        safe_env = {"PATH": os.environ.get("PATH", ""), "HOME": "/tmp"}
        for command in commands[:5]:
            if not isinstance(command, str) or not command.strip():
                return {"passed": False, "results": results, "error": "invalid test command"}
            try:
                argv = shlex.split(command)
            except ValueError:
                return {"passed": False, "results": results, "error": "invalid test command"}
            if not argv or not any(tuple(argv[:len(prefix)]) == prefix for prefix in _ALLOWED_TEST_PREFIXES):
                return {"passed": False, "results": results, "error": "test command is not allowed"}
            if any(x in {"-c", "--exec", "--eval"} for x in argv):
                return {"passed": False, "results": results, "error": "dangerous test argument"}
            # A test runner executes the *repository's* code (conftest.py,
            # pytest plugins, setup hooks). Running it directly on the host is
            # remote code execution as the service user — an untrusted clone
            # can read secrets or plant files. It must go through the sandbox.
            try:
                from src.agent_framework.sandbox import (
                    SandboxPolicy,
                    SandboxUnavailable,
                    build_command,
                )

                # A test runner executes the *repository's* code (conftest.py,
                # plugins, setup hooks), so it is remote code execution if left
                # on the host. It has to run inside the sandbox. Sandbox
                # *output capture* is avoided on purpose: a repo test may print
                # megabytes and `subprocess.run(capture_output=True)` would
                # buffer all of it (a host-memory blow-up the sandbox rlimits
                # cannot see). Spawn, read with a byte cap, kill on timeout.
                def _world_reachable(root: str) -> bool:
                    """The namespace is nobody; every ancestor needs o+x."""
                    probe = os.path.abspath(root)
                    while True:
                        try:
                            mode = os.stat(probe).st_mode
                        except OSError:
                            return False
                        if probe != "/" and not mode & 0o001:
                            return False
                        if probe == "/":
                            return True
                        probe = os.path.dirname(probe)

                # Prefer the service interpreter (venv). bwrap bind needs
                # traversal by the *caller*, while execution needs it by
                # `nobody`; when the caller is root those are skippable only
                # for the bind (the caller's identity is mapped in), and nobody
                # still needs o+x on every ancestor. Check the effective-mode
                # visibility for nobody, not merely "can I read it".
                import sys as _sys

                interp = os.path.realpath(_sys.executable)
                bin_dir = os.path.dirname(interp)
                prefix = os.path.dirname(os.path.dirname(interp))
                read_roots = [cwd, "/usr", "/usr/local", "/bin"]
                if os.path.isdir(prefix) and _world_reachable(bin_dir):
                    read_roots.append(prefix)
                    path_env = bin_dir + ":/usr/bin:/bin:/usr/local/bin"
                    service_python = interp
                else:
                    path_env = "/usr/bin:/bin:/usr/local/bin"
                    service_python = None

                # `python` / `pytest` may not exist under that PATH (a venv
                # `python3`-only tree, or Debian naming); resolve each form
                # explicitly so a whitelisted command still starts.
                def _resolve_python_argv(parts: list[str]) -> list[str]:
                    head = os.path.basename(parts[0])
                    found = service_python if (
                        head in {"python", "python3", "pytest"} and service_python
                    ) else None
                    if found is None:
                        for name in ("python3", "python"):
                            candidate = (
                                os.path.join(bin_dir, name) if service_python else ""
                            ) or shutil.which(name, path=path_env)
                            if candidate and os.path.exists(candidate):
                                found = candidate
                                break
                    if found is None:
                        return parts
                    if head == "pytest":
                        return [found, "-m", "pytest", *parts[1:]]
                    return [found, *parts[1:]]

                policy = SandboxPolicy(
                    read_roots=read_roots,
                    write_dir=cwd,
                    network=False,
                    timeout=180,
                    env={
                        "PATH": path_env,
                        "HOME": "/tmp",
                        "PYTHONPATH": "",
                        "VIRTUAL_ENV": "",
                    },
                )
                full_cmd = build_command(
                    policy, _resolve_python_argv(list(argv)), cwd=cwd
                )
                proc = subprocess.Popen(
                    full_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    stdout, stderr = proc.communicate(timeout=policy.timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    stdout, stderr = proc.communicate()
                    results.append({"command": command, "returncode": -9,
                                    "stdout": (stdout or "")[-_MAX_OUTPUT:],
                                    "stderr": "timed out"})
                    return {"passed": False, "results": results, "error": "test timeout"}
                stdout = (stdout or "")[-_MAX_OUTPUT:]
                stderr = (stderr or "")[-_MAX_OUTPUT:]
                results.append({"command": command, "returncode": proc.returncode,
                                "stdout": stdout, "stderr": stderr})
                if proc.returncode != 0:
                    return {"passed": False, "results": results, "error": "test command failed"}
            except SandboxUnavailable as exc:
                return {"passed": False, "results": results, "error": str(exc)}
            except OSError as exc:
                return {"passed": False, "results": results, "error": type(exc).__name__}
        return {"passed": True, "results": results}

    @staticmethod
    def _safe_plan(plan: dict) -> dict:
        return {"summary": str(plan.get("summary", ""))[:4000], "files": [
            {"path": item.get("path"), "operation": item.get("operation")}
            for item in plan.get("files", []) if isinstance(item, dict)
        ], "tests_to_run": plan.get("tests_to_run", []), "risk": plan.get("risk"),
            "confidence": plan.get("confidence")}

    async def _analyze_pull_request(self, owner: str, repo: str, number: int, action: str) -> Dict[str, Any]:
        pr = await asyncio.to_thread(self.github.get_pull_request, owner, repo, number)
        if not isinstance(pr, dict) or pr.get("message"):
            return {"success": False, "error": "unable to fetch pull request", "pull_request_number": number}
        diff = await asyncio.to_thread(self.github.get_pull_request_diff, owner, repo, number)
        analysis = await self.llm_client.analyze_issue(
            title=str(pr.get("title", "")), body=str(pr.get("body", "") or "") + "\n\nDiff:\n" + diff[:20000],
            labels=["pull_request"]
        ) if self.llm_client else {}
        return {"success": True, "work_item_type": "pull_request", "pull_request_number": number,
                "action": action, "pull_request": {"title": pr.get("title", ""), "url": pr.get("html_url", ""),
                "state": pr.get("state", ""), "draft": pr.get("draft", False),
                "changed_files": pr.get("changed_files", 0), "additions": pr.get("additions", 0),
                "deletions": pr.get("deletions", 0)}, "analysis": analysis,
                "mutation": {"performed": False, "reason": "analysis only"}}
