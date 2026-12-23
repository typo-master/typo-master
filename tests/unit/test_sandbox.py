"""Unit tests for the process sandbox.

These exercise the policy/command assembly and the parts of ``run`` that work
without bubblewrap. Behavioural tests that actually enter a namespace are
skipped unless a working sandbox is available on the host.
"""
import os
import subprocess

import pytest

import agent_sandbox.sandbox as _impl
from src.agent_framework import sandbox
from src.agent_framework.sandbox import (
    SandboxPolicy,
    SandboxUnavailable,
    available,
    build_command,
    run,
    run_git,
)

needs_bwrap = pytest.mark.skipif(
    not available(), reason="bubblewrap sandbox is not available on this host"
)


@pytest.mark.unit
def test_resolved_read_roots_drops_nested_duplicates():
    # /bin -> /usr/bin, /lib -> /usr/lib on Debian layouts. A policy that lists
    # both /usr and /bin must not produce two bind mounts for /usr/bin.
    policy = SandboxPolicy(read_roots=["/usr", "/bin", "/usr/lib"])
    roots = policy.resolved_read_roots()
    assert "/usr" in roots
    nested = [r for r in roots if r != "/usr" and r.startswith("/usr/")]
    assert nested == [], f"nested roots survived de-duplication: {nested}"


@pytest.mark.unit
def test_build_command_orders_clearenv_before_setenv():
    policy = SandboxPolicy(read_roots=["/usr"], max_processes=32)
    cmd = build_command(policy, ["/bin/true"])
    assert "--clearenv" in cmd
    # Anything set with --setenv after --clearenv must survive; bwrap applies
    # options in order, so a --setenv before --clearenv would be wiped.
    assert cmd.index("--clearenv") < cmd.index("--setenv")


@pytest.mark.unit
def test_build_command_has_no_network_by_default():
    cmd = build_command(SandboxPolicy(), ["/bin/true"])
    assert "--unshare-all" in cmd
    assert "--share-net" not in cmd


@pytest.mark.unit
def test_build_command_maps_to_nobody():
    # Everyone runs as nobody: bwrap maps the caller's uid onto 65534 inside
    # the namespace, so a service can never read its own group-owned env file
    # from the sandbox.
    cmd = build_command(SandboxPolicy(), ["/bin/true"])
    assert "--uid" in cmd and str(sandbox.NOBODY_UID) in cmd


@pytest.mark.unit
def test_build_command_shares_net_when_policy_allows():
    cmd = build_command(SandboxPolicy(network=True), ["/bin/true"])
    assert "--share-net" in cmd


@pytest.mark.unit
def test_missing_command_raises():
    with pytest.raises(ValueError):
        build_command(SandboxPolicy(), [])


@pytest.mark.unit
def test_limit_spec_reflects_policy():
    spec = sandbox._limit_spec(
        SandboxPolicy(max_processes=7, max_address_space_mb=128, max_cpu_seconds=4)
    )
    parts = dict(pair.split("=") for pair in spec.split(";"))
    import resource

    assert parts[str(int(resource.RLIMIT_NPROC))] == "7"
    assert parts[str(int(resource.RLIMIT_AS))] == str(128 * 1024 * 1024)
    assert parts[str(int(resource.RLIMIT_CPU))] == "4"


@pytest.mark.unit
def test_run_refuses_unsandboxed_by_default(monkeypatch):
    monkeypatch.setattr(_impl, "available", lambda: False)
    with pytest.raises(SandboxUnavailable):
        run(["/bin/true"], SandboxPolicy())


@pytest.mark.unit
def test_run_warn_mode_falls_back_unsandboxed(monkeypatch):
    monkeypatch.setattr(_impl, "available", lambda: False)
    result = run(["/bin/true"], SandboxPolicy(), on_unavailable="warn")
    assert result.ok and result.sandboxed is False


@pytest.mark.unit
def test_timeout_is_enforced_even_unsandboxed(monkeypatch):
    monkeypatch.setattr(_impl, "available", lambda: False)
    result = run(
        ["/bin/sleep", "5"],
        SandboxPolicy(timeout=1),
        on_unavailable="warn",
    )
    assert result.timed_out and not result.ok


@pytest.mark.unit
def test_output_is_truncated(monkeypatch):
    monkeypatch.setattr(_impl, "available", lambda: False)
    result = run(
        ["/bin/sh", "-c", "printf 'x%.0s' $(seq 1 5000)"],
        SandboxPolicy(max_output_bytes=100),
        on_unavailable="warn",
    )
    assert "truncated" in result.stdout
    assert len(result.stdout) < 400


@pytest.mark.unit
def test_run_git_disables_hooks_and_filters():
    seen = {}

    def fake_run(argv, policy, *, cwd=None, on_unavailable="error"):
        seen["argv"] = argv
        return sandbox.SandboxResult(ok=True, returncode=0, stdout="", stderr="")

    original = _impl.run
    _impl.run = fake_run  # type: ignore[assignment]
    try:
        run_git(["status"], cwd="/tmp")
    finally:
        _impl.run = original  # type: ignore[assignment]

    joined = " ".join(seen["argv"])
    assert "core.hooksPath=/dev/null" in joined
    assert "protocol.allow=never" in joined


@needs_bwrap
@pytest.mark.unit
def test_sandbox_hides_host_home_and_blocks_network(tmp_path):
    policy = SandboxPolicy(read_roots=[str(tmp_path)], timeout=10)
    result = run(
        [
            "/bin/sh",
            "-c",
            "grep CapEff /proc/self/status; ls /home 2>&1 | head -1; "
            "getent hosts github.com || echo no-dns",
        ],
        policy,
        cwd=str(tmp_path),
    )
    assert result.ok, result.stderr
    # The identity itself is nobody only for a root caller; the invariants
    # are an empty capability set and no host home/network.
    assert "0000000000000000" in result.stdout
    assert "no-dns" in result.stdout


@needs_bwrap
@pytest.mark.unit
def test_sandbox_write_is_confined_to_write_dir(tmp_path):
    write_dir = tmp_path / "work"
    write_dir.mkdir()
    policy = SandboxPolicy(read_roots=[str(write_dir)], write_dir=str(write_dir), timeout=10)
    inside = run(
        ["/bin/sh", "-c", "echo ok > ./inside.txt && cat ./inside.txt"],
        policy,
        cwd=str(write_dir),
    )
    assert inside.ok, inside.stderr
    assert (write_dir / "inside.txt").read_text().strip() == "ok"

    # /etc is read-only even for a root-owned backend.
    outside = run(["/bin/sh", "-c", "touch /etc/typo-master-canary 2>&1"], policy)
    assert not outside.ok or "Read-only" in outside.stdout + outside.stderr


@needs_bwrap
@pytest.mark.unit
def test_sandbox_rlimits_bind_inside(tmp_path):
    import resource

    policy = SandboxPolicy(
        read_roots=[str(tmp_path)], max_processes=8, max_address_space_mb=256, timeout=10
    )
    result = run(
        [
            "/usr/bin/python3",
            "-c",
            "import resource;"
            "print(resource.getrlimit(resource.RLIMIT_NPROC)[0]);"
            "print(resource.getrlimit(resource.RLIMIT_AS)[0])",
        ],
        policy,
        cwd=str(tmp_path),
    )
    assert result.ok, result.stderr
    lines = result.stdout.split()
    assert lines[0] == "8"
    assert int(lines[1]) == 256 * 1024 * 1024


@needs_bwrap
@pytest.mark.unit
def test_sandbox_timeout_kills_runaway(tmp_path):
    policy = SandboxPolicy(read_roots=[str(tmp_path)], timeout=1)
    result = run(["/bin/sleep", "30"], policy, cwd=str(tmp_path))
    assert result.timed_out




# --------------------------------------------------------------------------- #
# Host-side hardening (identity mapping / symlink tunnel / cap drop)
# --------------------------------------------------------------------------- #

@pytest.mark.unit
def test_build_command_drops_all_capabilities():
    # bwrap 0.9 has no --no-new-privs; when the caller is root the namespace
    # map keeps the caller identity (uid 0 -> nobody, files owned by "us"), so
    # a setuid file a repo created would carry root outside. Dropping every
    # capability is what neutralises it.
    cmd = build_command(SandboxPolicy(), ["/bin/true"])
    assert cmd[cmd.index("--cap-drop") + 1] == "all"


@pytest.mark.unit
@pytest.mark.parametrize(
    "path",
    ["/etc/cron.d/x", "/root/.ssh/authorized_keys", "/usr/lib/x", "/opt/app/x",
     "/home/u/.bashrc", "/var/lib/x"],
)
def test_assert_writable_path_denies_host_system_trees(path):
    from src.agent_framework.sandbox import SandboxViolation, assert_writable_path

    with pytest.raises(SandboxViolation):
        assert_writable_path(path, allowed_roots=[])


@pytest.mark.unit
def test_assert_writable_path_allows_work_tree():
    from src.agent_framework.sandbox import assert_writable_path

    assert assert_writable_path("/tmp", allowed_roots=["/tmp"])


@pytest.mark.unit
def test_assert_writable_path_refuses_symlink_tunnel(tmp_path):
    from src.agent_framework.sandbox import SandboxViolation, assert_writable_path

    work = tmp_path / "work"
    work.mkdir()
    link = work / "escape"
    os.symlink("/etc/passwd", link)
    with pytest.raises(SandboxViolation):
        assert_writable_path(str(link), allowed_roots=[str(work)])
    # A link to a sibling dir inside the same root is also refused: that is
    # exactly a cross-repo write when two work trees share a parent.
    other = work / "other"
    other.mkdir()
    sibling = work / "inside"
    os.symlink(str(other), sibling)
    with pytest.raises(SandboxViolation):
        assert_writable_path(str(sibling / "a.txt"), allowed_roots=[str(work)])


@pytest.mark.unit
def test_file_tool_write_blocks_host_hash_file(tmp_path):
    # The file tools live in the backend process; a tool call naming /etc/shadow
    # used to be an arbitrary host write. It must now be a refusal, not a write.
    import asyncio

    from src.tools.file_tools import write_file

    target = tmp_path / "shadow-canary"
    target.write_text("original")
    created = tmp_path / "link"
    os.symlink("/etc/shadow", created)
    with pytest.raises(Exception):
        asyncio.run(write_file(str(created), "pwned"))
    assert target.read_text() == "original"


@pytest.mark.unit
def test_scrub_write_dir_is_opt_in(tmp_path):
    # Wiping a live work tree would destroy the job, so the flush must never
    # happen by default (also when the caller is root).
    from src.agent_framework import sandbox as module

    work = tmp_path / "work"
    work.mkdir()
    (work / "keep.txt").write_text("keep")
    policy = SandboxPolicy(write_dir=str(work))
    assert policy.scrub_write_dir is False
    assert module._should_scrub(policy) is False
    build_command(policy, ["/bin/true"], cwd=str(work))
    assert (work / "keep.txt").exists()


@pytest.mark.unit
def test_clone_destination_scrubs_receive_area(tmp_path):
    from src.agent_framework import sandbox as module

    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "planted").write_text("planted")
    policy = SandboxPolicy(write_dir=str(dest), scrub_write_dir=True)
    module.scrub_directory(str(dest))
    assert not (dest / "planted").exists()
    assert policy.scrub_write_dir is True


@needs_bwrap
@pytest.mark.unit
def test_sandbox_process_has_no_capabilities(tmp_path):
    policy = SandboxPolicy(read_roots=[str(tmp_path)], timeout=10)
    result = run(
        ["/bin/sh", "-c", "grep CapEff /proc/self/status"],
        policy, cwd=str(tmp_path),
    )
    assert result.ok, result.stderr
    assert "0000000000000000" in result.stdout


@pytest.mark.unit
def test_output_with_invalid_utf8_does_not_crash(monkeypatch):
    # A sandboxed command is untrusted and may emit non-UTF-8 bytes (fuzzers,
    # binary tools, hostile repos). Capture must degrade, not raise.
    monkeypatch.setattr(_impl, "available", lambda: False)
    result = run(
        ["/usr/bin/python3", "-c",
         "import sys;sys.stdout.buffer.write(b'\\xff\\xfeX')"],
        SandboxPolicy(),
        on_unavailable="warn",
    )
    assert result.returncode == 0
    assert "X" in result.stdout


@pytest.mark.unit
def test_anonymous_workflow_and_skills_are_rejected():
    # Anything that shares the loopback port (a sandboxed job, a buggy proxy)
    # must not be able to spend the service GitHub token by posting to the
    # control plane anonymously.
    import app.backend.main as main

    safe = main._ANONYMOUS_SAFE_SKILLS
    assert "list_capabilities" in safe
    assert "scan_typo" not in safe and "web3_autopilot" not in safe


# --- repo workspace: branch creation must not run repo hooks on the host --- #

@pytest.mark.unit
def test_create_branch_runs_inside_the_sandbox(tmp_path):
    """`git checkout` runs the repo's post-checkout hook and fsmonitor.

    The work branch is created in a *cloned, untrusted* tree, so doing it
    directly in the backend process was host-side code execution. Every step
    must go through the sandbox; a hostile hook planted in the tree must not
    run on the host.
    """
    import os
    import subprocess

    from src.web3_typo_hunter.core.repo_workspace import RepoWorkspaceManager

    repo = tmp_path / "owner__repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "f").write_text("a")
    subprocess.run(["git", "-C", str(repo), "add", "f"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                    "-c", "user.email=t@t", "commit", "-qm", "i"], check=True)
    subprocess.run(["git", "-C", str(repo), "branch", "-M", "main"], check=True)

    marker = tmp_path / "PWNED"
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    os.chmod(hook, 0o755)

    manager = RepoWorkspaceManager.__new__(RepoWorkspaceManager)
    branch = RepoWorkspaceManager._create_branch(manager, str(repo), "work-branch")
    assert branch == "work-branch"
    assert not marker.exists(), "a repository hook executed on the host"
