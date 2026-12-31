"""验证各条 PR 路径都走 PRContentWriter，而不是固定模板。"""

import pytest

from src.web3_typo_hunter.core.contribution_orchestrator import ContributionOrchestrator


EN_README = (
    "# Widget\n\n"
    "A small widget library for building dashboards. Install it with pip and "
    "read the documentation for usage examples. Contributions are welcome.\n"
)


class FakeGitHub:
    def get_readme(self, owner, repo):
        return EN_README

    def get_contributing_guide(self, owner, repo):
        return None

    def get_pull_request_template(self, owner, repo):
        return None

    def get_repository(self, owner, repo):
        return {"description": "A widget library", "language": "Python"}


class FakeWorkspace:
    def prepare(self, owner, repo, branch_name=None):
        class WS:
            local_path = "/tmp/fake-ws"

        return WS()

    def write_file(self, ws, rel_path, content):
        return True

    def cleanup(self, ws):
        return True


class FakePRSubmitter:
    def __init__(self):
        self.calls = []

    def submit(self, ws, files, title, body, commit_message=None):
        self.calls.append(
            {"files": files, "title": title, "body": body, "commit_message": commit_message}
        )

        class Submission:
            success = True
            pr_url = "https://github.com/acme/widget/pull/1"
            pr_number = 1
            branch_name = "fix/issue-42"
            message = "created"
            error = None

            def as_dict(self):
                return {
                    "success": True,
                    "pr_url": self.pr_url,
                    "pr_number": self.pr_number,
                    "branch": self.branch_name,
                    "message": self.message,
                    "error": None,
                }

        return Submission()


class FakeLLM:
    is_enabled = True

    def __init__(self, reply):
        self.reply = reply
        self.calls = 0

    def generate_text(self, **kwargs):
        self.calls += 1
        return {"success": True, "text": self.reply}


@pytest.mark.unit
def test_issue_fix_pr_uses_llm_generated_english_text():
    github = FakeGitHub()
    prs = FakePRSubmitter()
    llm = FakeLLM(
        '{"title": "Fix #42: handle empty input", '
        '"body": "## Summary\\n\\nGuards `parse()` against empty input."}'
    )
    orch = ContributionOrchestrator(
        github_client=github, workspace_manager=FakeWorkspace(), pr_submitter=prs
    )

    result = orch.contribute_issue_fix_pr(
        "acme",
        "widget",
        42,
        {"src/widget.py": "def parse(value: str) -> int:\n    return int(value or 0)\n"},
        "- Guard against empty input in parse()",
        issue_title="Crash on empty input",
        llm_client=llm,
    )

    assert llm.calls == 1
    assert prs.calls[0]["title"] == "Fix #42: handle empty input"
    assert "Guards `parse()`" in prs.calls[0]["body"]
    assert result["pr_language"] == "en"
    assert result["pr_content_source"] == "llm"


@pytest.mark.unit
def test_translation_pr_uses_llm_generated_english_text(monkeypatch):
    github = FakeGitHub()
    prs = FakePRSubmitter()
    llm = FakeLLM(
        '{"title": "Add Chinese translation of README", '
        '"body": "## Summary\\n\\nAdds `README.zh.md` with a Chinese translation."}'
    )
    orch = ContributionOrchestrator(
        github_client=github, workspace_manager=FakeWorkspace(), pr_submitter=prs
    )

    async def fake_translate(self, translator, readme, target_lang):
        return {
            "success": True,
            "translated_content": "# 组件\n\n一个用于构建仪表盘的小型组件库。\n",
            "target_filename": "README.zh.md",
        }

    monkeypatch.setattr(ContributionOrchestrator, "_translate", fake_translate)

    result = orch.contribute_translation_pr("acme", "widget", target_lang="zh", llm_client=llm)

    assert llm.calls == 1
    assert prs.calls[0]["title"] == "Add Chinese translation of README"
    assert "README.zh.md" in prs.calls[0]["body"]
    assert result["target_file"] == "README.zh.md"
    assert result["pr_language"] == "en"
    assert result["pr_content_source"] == "llm"
