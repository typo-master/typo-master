"""The repo is public: no live-looking credential may be committed to it.

A real provider key sat in plaintext in three tracked files until
2027-01-01. This test fails on any file that looks like a live secret so
the same mistake cannot be merged again.
"""

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]

# Files that are allowed to mention credentials: documentation about *how* to
# configure them, and the tests that assert on placeholder values.
ALLOWED_SUFFIXES = (".pyc", ".png", ".jpg", ".ico", ".woff", ".woff2", ".ttf")

PLACEHOLDERS = (
    "sk-e2e-not-a-real-key",
    "sk-unit-test-key-not-a-secret",
    "sk-should-not-be-used",
    "sk-platform-only",
    "sk-from-file",
    "sk-xxxx",
    "<your key>",
    "your-api-key",
    "example",
    "placeholder",
    "dummy",
)

PATTERNS = (
    # A provider-looking key: sk- followed by 20+ non-space characters.
    ("sk-", 20),
    # GitHub tokens.
    ("ghp_", 20),
    ("github_pat_", 20),
)


def _looks_like_live_key(line: str) -> bool:
    lowered = line.lower()
    if any(marker in lowered for marker in PLACEHOLDERS):
        return False
    for prefix, min_len in PATTERNS:
        start = 0
        while True:
            idx = line.find(prefix, start)
            if idx < 0:
                break
            tail = line[idx + len(prefix):]
            run = 0
            for ch in tail:
                if ch.isalnum() or ch in "-_" or ch == "." and prefix != "sk-":
                    run += 1
                else:
                    break
            if run >= min_len:
                return True
            start = idx + len(prefix)
    return False


def _iter_text_files():
    """Only files git actually tracks: gitignored local config may hold keys."""
    import subprocess

    tracked = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=str(ROOT),
        capture_output=True,
        check=True,
    ).stdout.split(b"\0")
    for raw in tracked:
        if not raw:
            continue
        path = ROOT / raw.decode("utf-8", errors="ignore")
        if not path.is_file():
            continue
        if path.name == "test_no_committed_secrets.py":
            continue
        if path.suffix in ALLOWED_SUFFIXES:
            continue
        if path.stat().st_size > 512 * 1024:
            continue
        try:
            yield path, path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue


def test_no_live_looking_credentials_in_the_working_tree():
    offenders = []
    for path, text in _iter_text_files():
        for number, line in enumerate(text.splitlines(), start=1):
            if _looks_like_live_key(line):
                offenders.append(f"{path.relative_to(ROOT)}:{number}")
    assert not offenders, "credential-shaped strings found:\n" + "\n".join(offenders)


def test_the_known_leaked_file_no_longer_sets_env_at_import():
    """``tests/test_memory_with_llm.py`` used to assign os.environ on import.

    That both shipped a real key and poisoned later tests with a stale
    ``OPENAI_MODEL``; the module must stay free of module-level ``os.environ``
    writes.
    """
    source = (ROOT / "tests" / "test_memory_with_llm.py").read_text(encoding="utf-8")
    code_lines = [
        line for line in source.splitlines()
        if line.strip().startswith("os.environ[") or line.strip().startswith("os.environ.setdefault(")
    ]
    assert not code_lines, "module-level os.environ mutation reappeared: " + str(code_lines)
