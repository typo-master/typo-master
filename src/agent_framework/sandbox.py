"""Shim: the sandbox now lives in its own package.

The confinement layer moved to the standalone ``agent-sandbox`` repo so it can
be deployed and audited on its own machine (e.g. a VPS) while this product runs
elsewhere. This module re-exports the public surface under the old import path,
so every existing ``from src.agent_framework.sandbox import ...`` keeps working
and there is only one implementation of the sandbox in play.

Do not add logic here — change ``agent_sandbox.sandbox`` instead.
"""
from __future__ import annotations

from agent_sandbox.sandbox import (  # noqa: F401 - re-exported for callers
    BWRAP,
    NOBODY_UID,
    SandboxPolicy,
    SandboxResult,
    SandboxUnavailable,
    SandboxViolation,
    assert_writable_path,
    available,
    build_command,
    caller_is_root,
    mcp_stdio_policy,
    network_isolation_tools,
    run,
    run_git,
    sandbox_wrap_argv,
    scrub_directory,
)

__all__ = [
    "BWRAP",
    "NOBODY_UID",
    "SandboxPolicy",
    "SandboxResult",
    "SandboxUnavailable",
    "SandboxViolation",
    "assert_writable_path",
    "available",
    "build_command",
    "caller_is_root",
    "mcp_stdio_policy",
    "network_isolation_tools",
    "run",
    "run_git",
    "sandbox_wrap_argv",
    "scrub_directory",
]


# --------------------------------------------------------------------------- #
# Test/legacy compatibility: expose the underlying module's private helpers.
#
# Some callers (and the escape tests) reach for ``sandbox._limit_spec`` and
# monkeypatch ``sandbox.run`` / ``sandbox.available``. Patching through the
# re-exported names above would not reach the implementation, so this module
# forwards to the canonical module object for dynamic attribute access.
# --------------------------------------------------------------------------- #
import agent_sandbox.sandbox as _impl  # noqa: E402


def __getattr__(name):  # PEP 562: forward unknown attributes to the impl
    return getattr(_impl, name)
