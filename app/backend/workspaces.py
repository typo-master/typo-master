"""User workspaces: the product face of the remote sandbox.

The sandbox control plane (`sandbox_routes`) speaks a job protocol meant for
operators: an admin submits an argv, a remote runner executes it confined, and
the result is read back. That is infrastructure, not a product.

This module turns it into the product feature a user actually asked for:
*"run my project's code somewhere safe and show me what came out."*

Lifecycle of one workspace (one row):

    created  --upload files (archive unpacked into a staging dir)-->  files
    files    --POST /run (job submitted to the queue)-->             queued
    queued   --a worker claims it-->                                running
    running  --the worker reports-->                                done | failed
    queued/running --user cancels-->                                cancelled

Design decisions (each has a cost that was accepted deliberately):

* **One workspace == one directory on one worker.** The worker clamps every
  job's write dir to ``work_dir`` itself, so a job can only touch its own
  workspace tree. Files move in as an archive at create time; files come back
  as artifacts the worker collects from that same tree.
* **No shell string ever leaves the API.** The command is an argv vector, and
  ``/run`` additionally refuses argv[0] values that are not on a small set of
  toolchains. A compromised control plane can still submit arbitrary *allowed*
  commands — that is the documented threat model — but a user cannot smuggle
  ``/bin/rm`` through the product surface.
* **Every run is attributed to the user.** ``tenant_id`` is the user id, the
  runner signs the job and the result with the per-worker key, and the receipt
  verdict is stored and shown, so a forged result is flagged rather than trusted.
* **The user's credentials never travel.** No GitHub token, no LLM key, no
  service env is placed in the job. ``secret_env`` is reserved for future per-run
  secrets and is currently always empty.
"""
from __future__ import annotations

import io
import json
import contextlib
import os
import re
import posixpath
import shutil
import tarfile
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.agent_framework.logger import get_logger

logger = get_logger(__name__)

# Workspace sizes are bounded at upload time: the queue keeps job bodies in
# memory, and every artifact is carried back in the result.
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 2000
MAX_ARCHIVE_UNPACKED_BYTES = 32 * 1024 * 1024
MAX_COMMAND_CHARS = 4000
MAX_COMMAND_ARGS = 64

DEFAULT_RUN_TIMEOUT = 300.0
MIN_RUN_TIMEOUT = 5.0
MAX_RUN_TIMEOUT = 1800.0
# The worker's artifact collector skips VCS/cache trees, so a single glob is
# enough here; the per-file and per-job byte budgets bound the result.
DEFAULT_ARTIFACTS = ["**/*"]

_ALLOWED_COMMANDS = frozenset({
    "python", "python3", "pytest", "pip", "pip3", "uv",
    "node", "npm", "npx",
    "go", "cargo", "java", "mvn", "gradle",
    "make", "cmake", "gcc", "g++", "clang",
    "sh", "bash", "ruby", "php", "dotnet",
})

# `-m` modules a workspace may ask the interpreter to run. An allowlist, not a
# denylist: `python -m http.server` would bind a listener (and `-m pip install`
# would mutate an environment a later run inherits), so only test runners and
# in-tree scripts are admitted.
_ALLOWED_MODULES = frozenset({"pytest", "unittest", "pipenv"})

STATUSES = ("created", "queued", "running", "done", "failed", "cancelled")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def _env_bounded(name: str, default: int, low: int, high: int) -> int:
    """An env int clamped to a sane range, so a typo cannot disable a gate."""
    value = _env_int(name, default)
    return max(low, min(value, high))


# The *job body* re-ships the unpacked tree to the worker on every run, so the
# worker's per-job input budget (4 MB decoded by default) — not the 32 MB
# archive cap — is the real ceiling. An archive that unpacks to more used to be
# accepted and then fail on every run with "input file is too large"; refuse it
# at upload time instead, where the user can shrink it. Raise this only
# together with the worker's own budget/ceiling.
MAX_RUN_INPUT_BYTES = _env_bounded(
    "TYPOMASTER_WORKSPACE_MAX_INPUT_BYTES", 4_000_000, 1_000_000, 32_000_000
)


# Per-user quotas. The endpoint is open to *any* logged-in user, and there is
# no global rate limiter in front of it: without these, one account can fill the
# shared staging disk (8 MB upload -> 32 MB unpacked each) and block every
# worker with long-running jobs. Defaults are generous for a real user and still
# bound a single account; every value can be raised per deployment.
MAX_WORKSPACES_PER_USER = _env_int("TYPOMASTER_MAX_WORKSPACES_PER_USER", 20)
MAX_RUNS_PER_DAY_PER_USER = _env_int("TYPOMASTER_MAX_RUNS_PER_DAY_PER_USER", 200)
MAX_ACTIVE_RUNS_PER_USER = _env_int("TYPOMASTER_MAX_ACTIVE_RUNS_PER_USER", 2)
# Refuse a new upload when the filesystem the staging dir lives on is nearly
# full. Each account can hold MAX_WORKSPACES_PER_USER × MAX_RUN_INPUT_BYTES of
# unpacked staging, and the control plane shares its disk with the database and
# the rest of the host: a full disk here takes the API down for *everyone*, so
# this is a hard gate rather than a warning.
MIN_FREE_BYTES_FOR_UPLOAD = _env_int(
    "TYPOMASTER_MIN_FREE_BYTES_FOR_UPLOAD", 512 * 1024 * 1024
)

# Resource bounds a workspace job asks for. The worker clamps these again
# against its own ceiling, so this is the *product's* share of a shared
# worker, not a promise: 1 GiB address space, 128 processes, 120 s CPU.
WORKSPACE_RESOURCE_POLICY = {
    "max_address_space_mb": _env_int("TYPOMASTER_WORKSPACE_MAX_MEMORY_MB", 1024),
    "max_processes": _env_int("TYPOMASTER_WORKSPACE_MAX_PROCS", 128),
    "max_cpu_seconds": _env_int("TYPOMASTER_WORKSPACE_MAX_CPU_SECONDS", 120),
}

# Capabilities a workspace job needs from the worker that runs it. Declared
# once: the submission uses it, and the read side uses the same list to explain
# why a queued run has not started (a queue that silently holds a job no
# worker can match looks like a hang).
#
#   * `net-isolated` is deliberately absent: the job asks for no network at all,
#     so it already runs in an empty network namespace.
#   * `cgroup-limits` is required because the caller asked for a bounded share
#     of a shared worker: without a per-job kernel cgroup the worker could only
#     promise rlimits, and the measured failure was one job drawing the 2 GB
#     worker down to ~0.1 GB.
WORKSPACE_REQUIRES = ["sandbox", "files", "artifacts", "reset", "cgroup-limits"]


class _RunWindow:
    """Per-user sliding one-day window for run submissions (in-process).

    Counts *submissions*, not successes, so a user who immediately cancels still
    spends budget — that is the point of the limit. A restarted process forgets
    the window; the per-user workspace cap and the worker queue remain the
    cross-restart bound.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: Dict[str, List[float]] = {}

    def check_and_use(self, user_id: str, limit: int) -> None:
        now = time.time()
        with self._lock:
            stale = [u for u, ev in self._events.items()
                     if not ev or now - ev[-1] > 86400]
            for user in stale:
                self._events.pop(user, None)
            events = [t for t in self._events.get(user_id, []) if now - t <= 86400]
            if limit and len(events) >= limit:
                raise WorkspaceError(
                    f"daily run limit reached ({limit} per 24h); try again later")
            events.append(now)
            self._events[user_id] = events


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now() -> float:
    return time.time()


class WorkspaceError(ValueError):
    """A user-facing refusal (bad archive, disallowed command, …)."""


# --------------------------------------------------------------------------- #
# archive handling
# --------------------------------------------------------------------------- #


def _safe_member_path(name: str) -> Optional[str]:
    """Normalise an archive member path, refusing anything that could escape.

    Zip/tar entries can carry ``../``, absolute paths or (on tar) a symlink to
    ``/etc/shadow``. None of that may be created on the worker: we reject the
    whole archive rather than silently skipping, so a user learns their upload
    was not what they thought.
    """
    normalised = name.replace("\\", "/").strip()
    if not normalised or normalised in {".", ".."}:
        return None
    if normalised.startswith("/") or normalised.startswith("~"):
        raise WorkspaceError(f"unsafe archive member: {name!r}")
    parts = posixpath.normpath(normalised).split("/")
    if parts and parts[0] in {"..", ""}:
        raise WorkspaceError(f"unsafe archive member: {name!r}")
    if any(part == ".." for part in parts):
        raise WorkspaceError(f"unsafe archive member: {name!r}")
    return "/".join(parts)


def extract_archive(payload: bytes, filename: str, destination: str,
                    max_unpacked: Optional[int] = None) -> int:
    """Unpack a .zip / .tar(.gz) into ``destination``; return the file count.

    The destination must be empty and inside the workspace root. Members are
    validated one by one, symlinks and devices are refused outright, and both
    the member count and the unpacked size are capped. ``max_unpacked`` lets a
    caller (workspaces) apply the tighter budget its job body must honour.
    """
    budget = int(max_unpacked or MAX_ARCHIVE_UNPACKED_BYTES)
    os.makedirs(destination, exist_ok=True)
    name = (filename or "").lower()
    count = 0

    def _check_budget(current: int, incoming: int) -> int:
        if current + incoming > budget:
            raise WorkspaceError(
                "archive unpacks to more than the allowed size "
                f"({budget / (1024 * 1024):.1f} MB after decompression)"
            )
        return current + incoming

    if name.endswith(".zip"):
        try:
            archive = zipfile.ZipFile(io.BytesIO(payload))
        except zipfile.BadZipFile as exc:
            raise WorkspaceError(f"not a valid zip archive: {exc}") from exc
        # A rejected archive must not leave half of itself on disk: the caller
        # removes the staging dir today, but not every caller did (or will).
        with archive, contextlib.ExitStack() as staged:
            staged.callback(shutil.rmtree, destination, True)
            unpacked = 0
            for info in archive.infolist():
                if info.is_dir():
                    continue
                if info.file_size and info.file_size > budget:
                    raise WorkspaceError(
                        f"archive member {info.filename!r} is too large on its own")
                rel = _safe_member_path(info.filename)
                if rel is None:
                    continue
                count += 1
                if count > MAX_ARCHIVE_MEMBERS:
                    raise WorkspaceError("archive has too many members")
                unpacked = _check_budget(unpacked, max(0, info.file_size))
                target = os.path.join(destination, rel)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with archive.open(info) as source, open(target, "wb") as sink:
                    shutil.copyfileobj(source, sink)
            staged.pop_all()
        return count

    if name.endswith(".tar") or name.endswith(".tar.gz") or name.endswith(".tgz"):
        mode = "r:gz" if name.endswith((".tar.gz", ".tgz")) else "r:"
        try:
            archive = tarfile.open(fileobj=io.BytesIO(payload), mode=mode)
        except tarfile.TarError as exc:
            raise WorkspaceError(f"not a valid tar archive: {exc}") from exc
        with archive, contextlib.ExitStack() as staged:
            staged.callback(shutil.rmtree, destination, True)
            unpacked = 0
            for member in archive.getmembers():
                if member.isdir():
                    continue
                if not member.isfile():
                    # Symlinks, hardlinks, devices and fifos are exactly the
                    # smuggled-escape shapes; refuse the archive instead of
                    # guessing what the user meant.
                    raise WorkspaceError(
                        f"archive contains a non-regular entry: {member.name!r}"
                    )
                rel = _safe_member_path(member.name)
                if rel is None:
                    continue
                count += 1
                if count > MAX_ARCHIVE_MEMBERS:
                    raise WorkspaceError("archive has too many members")
                unpacked = _check_budget(unpacked, max(0, member.size))
                target = os.path.join(destination, rel)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    continue
                with source, open(target, "wb") as sink:
                    shutil.copyfileobj(source, sink)
            staged.pop_all()
        return count

    raise WorkspaceError("supported archives: .zip, .tar, .tar.gz, .tgz")


# --------------------------------------------------------------------------- #
# command security policy
# --------------------------------------------------------------------------- #


def _resolve_argv0(token: str) -> str:
    head = os.path.basename(token.strip())
    if not head:
        raise WorkspaceError("command is empty")
    return head


def _argv0_allowed(prefix: str) -> bool:
    """The toolchain allowlist. ``python -m pytest`` is python, not ``-m``."""
    return prefix.lower() in _ALLOWED_COMMANDS


def parse_command(command: str) -> List[str]:
    """Turn the user's command string into a validated argv vector.

    This rejects rather than rewrites: a command that is not obviously a
    toolchain invocation gets an error the user can act on. ``/`` in argv[0]
    is refused (no ``./evil.sh``), and shell metacharacters are refused because
    they would only make sense if something executed a string — nothing does.
    """
    if not command or not command.strip():
        raise WorkspaceError("command is empty")
    if len(command) > MAX_COMMAND_CHARS:
        raise WorkspaceError("command is too long")
    try:
        import shlex

        argv = shlex.split(command)
    except ValueError as exc:
        raise WorkspaceError(f"command could not be parsed: {exc}") from exc
    if not argv:
        raise WorkspaceError("command is empty")
    if len(argv) > MAX_COMMAND_ARGS:
        raise WorkspaceError("too many arguments")

    literal = command.strip()
    # A shell string is never executed, so these would be inert anyway; refusing
    # them tells the user plainly that `a && b` is not how this works.
    for marker in ("&&", "||", ";", "|", "`", "$(", ">", "<"):
        if marker in literal:
            raise WorkspaceError(
                f"shell operators are not supported ({marker}); supply one argv vector"
            )

    head = argv[0]
    if "/" in head or head.startswith("~"):
        raise WorkspaceError("command must be a bare tool name (no paths)")
    resolved = _resolve_argv0(head)
    if not _argv0_allowed(resolved):
        allowed = ", ".join(sorted(_ALLOWED_COMMANDS))
        raise WorkspaceError(f"command {head!r} is not allowed (allowed: {allowed})")
    # ``-c`` / ``--exec`` / ``--eval`` hand the tool an arbitrary *string* to run,
    # which is exactly the escape hatch this allowlist exists to close: inside it
    # the user could invoke any binary in the sandbox, not just the toolchain.
    # A workspace runs its project's files, so a script path is always available.
    if any(token in {"-c", "--exec", "--eval", "-e"} for token in argv[1:]):
        raise WorkspaceError(
            "inline code flags (-c/--eval) are not supported; run a file in the workspace"
        )
    # ``python -m <module>`` picks what runs, so the module must be allowlisted.
    # ``-m`` after a non-interpreter command (``go mod ...``) is unrelated.
    if resolved in {"python", "python3"} and "-m" in argv[1:]:
        index = argv.index("-m")
        module = argv[index + 1].split(":", 1)[0] if index + 1 < len(argv) else ""
        if module not in _ALLOWED_MODULES:
            raise WorkspaceError(
                f"python module {module or '(missing)'!r} is not allowed "
                f"(allowed: {', '.join(sorted(_ALLOWED_MODULES))})"
            )
    return [str(part) for part in argv]


def normalise_artifacts(patterns: Optional[List[str]]) -> List[str]:
    """Bound the artifact globs. Empty means "the default set"."""
    if not patterns:
        return list(DEFAULT_ARTIFACTS)
    cleaned: List[str] = []
    for pattern in patterns[:16]:
        text = str(pattern or "").strip()
        if not text:
            continue
        if os.path.isabs(text) or ".." in text.split("/"):
            raise WorkspaceError(f"artifact pattern escapes the workspace: {text!r}")
        cleaned.append(text)
    return cleaned or list(DEFAULT_ARTIFACTS)


# --------------------------------------------------------------------------- #
# persistence
# --------------------------------------------------------------------------- #


@dataclass
class Workspace:
    workspace_id: str
    user_id: str
    name: str
    status: str = "created"
    job_id: str = ""
    worker_id: Optional[str] = None
    file_count: int = 0
    command: str = ""
    timeout: float = DEFAULT_RUN_TIMEOUT
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    # Where the uploaded files are staged, if this process owns them. The path
    # is never shown to the browser: it names a host directory.
    staging_path: str = ""
    cancel_requested: bool = False


class WorkspaceStore:
    """Workspaces in MySQL, staged files on disk, queue state in the control plane.

    The control plane's queue is the source of truth for *running* jobs; this
    table is the source of truth for *what the user sees*. They are reconciled
    by a background thread that mirrors queue transitions into the table, so a
    service restart mid-job still converges.
    """

    def __init__(self, storage: Any, staging_root: str, queue: Any,
                 tokens: Any) -> None:
        self.storage = storage
        self.staging_root = staging_root
        self.queue = queue
        self.tokens = tokens
        os.makedirs(self.staging_root, exist_ok=True)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- rows -------------------------------------------------------------- #
    def _row_to_workspace(self, row: Dict[str, Any]) -> Workspace:
        return Workspace(
            workspace_id=str(row["workspace_id"]),
            user_id=str(row["user_id"]),
            name=str(row.get("name") or ""),
            status=str(row.get("status") or "created"),
            job_id=str(row.get("job_id") or ""),
            worker_id=row.get("worker_id"),
            file_count=int(row.get("file_count") or 0),
            command=str(row.get("command") or ""),
            timeout=float(row.get("timeout") or DEFAULT_RUN_TIMEOUT),
            created_at=str(row.get("created_at") or ""),
            updated_at=str(row.get("updated_at") or ""),
            result=self.storage._load_json(row.get("result_json")),
            error=row.get("error_text"),
            cancel_requested=bool(row.get("cancel_requested")),
        )

    def save(self, workspace: Workspace) -> None:
        workspace.updated_at = _now_iso()
        try:
            self.storage.save_workspace(workspace.__dict__)
        except Exception:  # noqa: BLE001 - persistence must not kill the caller
            logger.exception("could not persist workspace %s", workspace.workspace_id)

    def get(self, workspace_id: str) -> Optional[Workspace]:
        row = self.storage.get_workspace(workspace_id)
        return self._row_to_workspace(row) if row else None

    def list_for_user(self, user_id: str, limit: int = 50) -> List[Workspace]:
        rows = self.storage.list_workspaces(user_id, limit=limit)
        return [self._row_to_workspace(row) for row in rows]

    def staging_dir(self, workspace_id: str, user_id: str = "") -> str:
        """<root>/<workspace-id>. The workspace id is a server-minted UUID.

        The id is unguessable, but a per-user *subdirectory* was the comment's
        promise and is not needed for isolation: nothing lists the root, and
        rows are filtered by user_id. What did matter is that a path handed in
        from outside (delete) must be re-derived from the stored row and checked
        to be inside the staging root, which ``_staging_for`` does.
        """
        return os.path.join(self.staging_root, "e2e", workspace_id)

    def _staging_for(self, workspace: Workspace) -> str:
        """Re-derive the staging path and refuse anything outside the root."""
        candidate = self.staging_dir(workspace.workspace_id)
        real_candidate = os.path.realpath(candidate)
        real_root = os.path.realpath(self.staging_root)
        if real_candidate != real_root and not real_candidate.startswith(
                real_root.rstrip("/") + "/"):
            raise WorkspaceError("workspace staging path escaped the root")
        return candidate

    def create(self, *, user_id: str, name: str, payload: bytes,
               filename: str) -> Workspace:
        if payload is None or len(payload) == 0:
            raise WorkspaceError("an archive is required")
        if len(payload) > MAX_UPLOAD_BYTES:
            raise WorkspaceError(
                f"upload is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB"
            )
        # Disk headroom: staging shares a filesystem with the database and the
        # rest of the service. A full disk there is an outage for every user,
        # not just the uploader, so refuse while there is still room to answer.
        if MIN_FREE_BYTES_FOR_UPLOAD:
            try:
                free = shutil.disk_usage(self.staging_root).free
            except OSError:
                free = None
            if free is not None and free < MIN_FREE_BYTES_FOR_UPLOAD:
                raise WorkspaceError(
                    "the service is out of storage for new uploads right now; "
                    "try again later"
                )
        # Per-user cap: every row keeps a staging tree on the shared data dir and
        # can be re-run; without a cap one account can fill the disk. A storage
        # object without the counter (older deployments, test doubles) skips the
        # *count* but keeps every byte cap above.
        counter = getattr(self.storage, "count_user_workspaces", None)
        owned = counter(user_id) if callable(counter) else 0
        if MAX_WORKSPACES_PER_USER and owned >= MAX_WORKSPACES_PER_USER:
            raise WorkspaceError(
                f"workspace limit reached ({MAX_WORKSPACES_PER_USER} per user); "
                "delete an old workspace first")
        workspace = Workspace(
            workspace_id=str(uuid.uuid4()),
            user_id=user_id,
            name=(name or filename or "workspace")[:128],
        )
        staging = self._staging_for(workspace)
        try:
            # The tighter of the queue-body budget and the generic cap: the
            # job re-ships this tree on every run, so unpacking more than the
            # worker will accept would only fail later, per run.
            file_count = extract_archive(
                payload, filename, staging,
                max_unpacked=min(MAX_ARCHIVE_UNPACKED_BYTES, MAX_RUN_INPUT_BYTES),
            )
        except WorkspaceError:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        except Exception as exc:  # noqa: BLE001 - corrupt archive shapes
            shutil.rmtree(staging, ignore_errors=True)
            raise WorkspaceError(f"archive could not be unpacked: {exc}") from exc
        if file_count == 0:
            shutil.rmtree(staging, ignore_errors=True)
            raise WorkspaceError("the archive contained no files")
        workspace.file_count = file_count
        workspace.staging_path = staging
        self.save(workspace)
        return workspace

    # -- run --------------------------------------------------------------- #

    def submit_run(self, workspace_id: str, *, user_id: str, command: str,
                   timeout: Optional[float],
                   artifacts: Optional[List[str]]) -> Workspace:
        workspace = self.get(workspace_id)
        if workspace is None or workspace.user_id != user_id:
            raise WorkspaceError("workspace not found")
        if workspace.status in {"queued", "running"}:
            raise WorkspaceError("a run is already in progress for this workspace")
        # Per-user run budget (24h window). Enforced here, before any work, so a
        # burst of scripted submissions is refused rather than queued.
        # Per-user concurrency: a user may only have a small number of jobs
        # queued/leased at the same time (workers are a shared, finite pool).
        active = getattr(self.queue, "tenant_active_count", None)
        if callable(active) and MAX_ACTIVE_RUNS_PER_USER:
            if active(str(user_id)) >= MAX_ACTIVE_RUNS_PER_USER:
                raise WorkspaceError(
                    f"too many runs in flight ({MAX_ACTIVE_RUNS_PER_USER}); "
                    "wait for one to finish")
        get_run_window().check_and_use(user_id, MAX_RUNS_PER_DAY_PER_USER)
        argv = parse_command(command)
        patterns = normalise_artifacts(artifacts)
        effective_timeout = float(timeout or workspace.timeout or DEFAULT_RUN_TIMEOUT)
        effective_timeout = max(MIN_RUN_TIMEOUT, min(effective_timeout, MAX_RUN_TIMEOUT))

        # Re-stage the workspace's files for this run. The worker clears its
        # own job directory before writing inputs, so this re-upload is also
        # how a second run sees a clean tree.
        staging = self._staging_for(workspace)
        files: Dict[str, str] = {}
        if os.path.isdir(staging):
            files = self._encode_files(staging)
        if not files:
            raise WorkspaceError("this workspace has no uploaded files; create a new one")

        try:
            job = self.queue.enqueue(
                argv=argv,
                # ``reset_work_dir`` is honoured by the runner: a re-run starts
                # from an empty tree so stale artefacts cannot leak between runs.
                policy={"network": False, "timeout": effective_timeout,
                        "reset_work_dir": True,
                        # The worker now removes its job root unconditionally
                        # (it owns the path it minted), so this flag is only a
                        # belt for an older worker that still reads it.
                        "cleanup_work_dir": True,
                        # Ask for a bounded share of the worker, not bwrap's
                        # 4 GiB default: measured, a job allocating 1.8 GB on
                        # the 2 GB worker ran the host down to ~0.1 GB free and
                        # survived only on swap. The worker clamps these to its
                        # own ceiling; asking for less here keeps one user's
                        # job from starving the machine other users run on.
                        **WORKSPACE_RESOURCE_POLICY},
                # No credentials travel with a user job. HOME points at the job's
                # own tree so any CLI state a tool writes stays inside it.
                env={"HOME": ".", "GIT_TERMINAL_PROMPT": "0"},
                work_subdir=workspace_id,
                artifacts=patterns,
                files=files,
                lease_seconds=60.0,
                tenant_id=str(user_id),
                agent_type="shell",
                secret_env=[],
                # What this job needs from the worker (single source: see
                # WORKSPACE_REQUIRES), so the queue routes it only to a worker
                # that can keep the promises the product makes.
                requires=list(WORKSPACE_REQUIRES),
            )
        except Exception as exc:  # noqa: BLE001 - queue persistence issues surface
            raise WorkspaceError(f"could not submit the job: {exc}") from exc
        workspace.status = "queued"
        workspace.job_id = job.id
        workspace.command = command
        workspace.timeout = effective_timeout
        workspace.error = None
        workspace.result = None
        workspace.cancel_requested = False
        self.save(workspace)
        return workspace

    @staticmethod
    def _encode_files(root: str) -> Dict[str, str]:
        """Walk a staged tree and encode each regular file for the job body.

        Symlinks and special files are skipped rather than followed: the staging
        tree came from an archive we already validated, but a second pass here
        is cheap and keeps a future upload path from silently widening it.
        The total encoded size is capped at the queue's body expectation.
        """
        import base64

        encoded: Dict[str, str] = {}
        total = 0
        for dirpath, _dirnames, filenames in os.walk(root):
            for filename in filenames:
                full = os.path.join(dirpath, filename)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                try:
                    with open(full, "rb") as handle:
                        data = handle.read()
                except OSError:
                    continue
                total += len(data)
                if total > MAX_RUN_INPUT_BYTES:
                    raise WorkspaceError(
                        "workspace files are larger than one run may ship "
                        f"({MAX_RUN_INPUT_BYTES // (1024 * 1024)} MB); remove large files"
                    )
                encoded[rel] = base64.b64encode(data).decode("ascii")
        return encoded

    def cancel(self, workspace_id: str, user_id: str) -> Workspace:
        workspace = self.get(workspace_id)
        if workspace is None or workspace.user_id != user_id:
            raise WorkspaceError("workspace not found")
        if workspace.status not in {"queued", "running"} or not workspace.job_id:
            raise WorkspaceError("nothing to cancel")
        outcome = self.queue.cancel(workspace.job_id)
        workspace.cancel_requested = True
        if outcome == "dropped":
            workspace.status = "cancelled"
            workspace.error = "cancelled before start"
        self.save(workspace)
        return workspace

    def delete(self, workspace_id: str, user_id: str) -> None:
        workspace = self.get(workspace_id)
        if workspace is None or workspace.user_id != user_id:
            raise WorkspaceError("workspace not found")
        if workspace.job_id:
            # A *running* job must not simply be dropped from the queue: the
            # worker still holds it, keeps executing, then reports to an id the
            # queue no longer knows (404) and retries five times before giving
            # up — and its work dir is never cleaned because cleanup happens
            # only after a result is produced. Signal a cancel instead (the
            # worker stops at the next heartbeat and reports normally), and
            # only discard a job nobody is executing.
            try:
                outcome = self.queue.cancel(workspace.job_id)
                # Only a *leased* job has a worker executing it; everything
                # else can be dropped outright (nobody will ever report).
                if outcome != "signalled":
                    self.queue.discard(workspace.job_id)
            except Exception:  # noqa: BLE001 - best effort
                pass
        shutil.rmtree(self._staging_for(workspace), ignore_errors=True)
        self.storage.delete_workspace(workspace_id)

    # -- reconciliation ---------------------------------------------------- #
    def sync_once(self) -> int:
        """Mirror queue state into rows. Returns how many rows changed."""
        changed = 0
        try:
            rows = self.storage.list_workspaces_by_status(["queued", "running"])
        except Exception:  # noqa: BLE001 - reconciliation must not die
            logger.exception("workspace reconciliation could not read rows")
            return 0
        for row in rows:
            workspace = self._row_to_workspace(row)
            if not workspace.job_id:
                continue
            job = self.queue.get(workspace.job_id)
            if job is None:
                # The queue TTL pruned the job while the row still says "running".
                workspace.status = "failed"
                workspace.error = "the job was lost (queue pruned it); run it again"
                self.save(workspace)
                changed += 1
                continue
            if job.state == "leased" and workspace.status != "running":
                workspace.status = "running"
                workspace.worker_id = job.worker_id
                self.save(workspace)
                changed += 1
            elif job.state in {"done", "failed"}:
                result = job.result if isinstance(job.result, dict) else {}
                verdict = job.receipt or {}
                workspace.result = {
                    "ok": bool(result.get("ok")),
                    "returncode": result.get("returncode"),
                    "stdout": str(result.get("stdout") or "")[:64_000],
                    "stderr": str(result.get("stderr") or "")[:64_000],
                    "timed_out": bool(result.get("timed_out")),
                    "cancelled": bool(result.get("cancelled")),
                    "sandboxed": bool(result.get("sandboxed", True)),
                    "artifacts": _bounded_artifacts(result.get("artifacts")),
                    "receipt_verified": bool(verdict.get("verified")),
                    "receipt_problems": list(verdict.get("problems") or []),
                    # The per-task sandbox the job ran in: its cgroup (kernel
                    # limit or rlimits only, and why), whether it was released,
                    # whether a leftover was killed. Signed by the worker.
                    "sandbox": _bounded_sandbox(result.get("sandbox")),
                }
                if workspace.cancel_requested or result.get("cancelled"):
                    workspace.status = "cancelled"
                else:
                    workspace.status = "done" if result.get("ok") else "failed"
                workspace.worker_id = job.worker_id or workspace.worker_id
                if workspace.status == "failed":
                    stderr_tail = (result.get("stderr") or "").strip()
                    last_line = stderr_tail.splitlines()[-1] if stderr_tail else ""
                    workspace.error = str(
                        result.get("error")
                        or last_line
                        or f"command exited with {result.get('returncode')}"
                    )[:400]
                # The host-side staging copy is kept: a workspace is meant to
                # be run again (fix the code, re-run) without re-uploading.
                self.save(workspace)
                changed += 1
        return changed

    def start_sync_loop(self, interval: float = 5.0) -> None:
        if self._thread is not None:
            return

        def loop() -> None:
            while not self._stop.wait(interval):
                try:
                    self.sync_once()
                except Exception:  # noqa: BLE001
                    logger.exception("workspace sync loop failed")

        self._thread = threading.Thread(target=loop, daemon=True, name="ws-sync")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


def _bounded_artifacts(raw: Any) -> Dict[str, Any]:
    """Trim artifacts to what the UI can show without bloating a result row."""
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}
    for path, payload in list(raw.items())[:64]:
        if not isinstance(payload, dict):
            continue
        entry: Dict[str, Any] = {}
        if "text" in payload:
            text = str(payload.get("text") or "")
            entry["text"] = text[:200_000]
            entry["truncated"] = len(text) > 200_000
        elif "error" in payload:
            entry["error"] = str(payload.get("error"))[:400]
        if entry:
            out[str(path)[:400]] = entry
    return out


_HOST_PATH_PATTERNS = (
    # Worker-side job dirs and the control plane's own data dir, as they appear
    # in stdout/stderr ("Permission denied: '/srv/agent-sandbox/...'") or a
    # staging error. The browser must not learn the deployment layout.
    re.compile(r"/srv/agent-sandbox(?:/\S*)?"),
    re.compile(r"/var/lib/typomaster(?:/\S*)?"),
    re.compile(r"/opt/typomaster(?:/\S*)?"),
)


def _scrub_result(result: Any) -> Any:
    """Scrub host paths from a stored result before it reaches the browser."""
    if not isinstance(result, dict):
        return result
    out = dict(result)
    for key in ("stdout", "stderr", "error"):
        if isinstance(out.get(key), str):
            out[key] = scrub_host_paths(out[key])
    artifacts = out.get("artifacts")
    if isinstance(artifacts, dict):
        scrubbed: Dict[str, Any] = {}
        for key, value in artifacts.items():
            path = scrub_host_paths(str(key))
            if isinstance(value, dict):
                value = dict(value)
                for field in ("text", "error"):
                    if isinstance(value.get(field), str):
                        value[field] = scrub_host_paths(value[field])
            scrubbed[path] = value
        out["artifacts"] = scrubbed
    return out


def scrub_host_paths(text: str) -> str:
    """Replace host deployment paths in text shown to the user."""
    if not text:
        return text
    for pattern in _HOST_PATH_PATTERNS:
        text = pattern.sub("<path>", text)
    return text


def _bounded_sandbox(raw: Any) -> Dict[str, Any]:
    """Keep a signed sandbox blob small enough to store on a workspace row.

    The worker's own ``as_dict`` is already small; this re-caps it so a rogue
    worker cannot inflate the result column. Unknown keys are kept (the worker
    may learn to report more), but only scalars, lists of scalars and the
    ``limits`` mapping.
    """
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}
    for key, value in list(raw.items())[:16]:
        name = str(key)[:40]
        if isinstance(value, (bool, int, float)) or value is None:
            out[name] = value
        elif isinstance(value, str):
            out[name] = value[:400]
        elif isinstance(value, dict):
            out[name] = {str(k)[:40]: (
                v if isinstance(v, (bool, int, float)) or v is None else str(v)[:80]
            ) for k, v in list(value.items())[:8]}
        elif isinstance(value, (list, tuple)):
            out[name] = [
                v if isinstance(v, (bool, int, float)) or v is None else str(v)[:80]
                for v in list(value)[:16]
            ]
    return out


# Fields of the worker's `sandbox` lifecycle blob that a browser may see. The
# cgroup id and the work-dir name are deliberately dropped: the first names
# host kernel state, the second is a host directory name. A job that reports a
# new key does not widen this surface by itself.
_PUBLIC_SANDBOX_FIELDS = (
    "cgroup", "reason", "oom_killed", "released", "leftover_killed",
)


def _public_sandbox_info(result: Dict[str, Any]) -> Dict[str, Any]:
    """Trim the worker's sandbox blob to what a user may be shown."""
    raw = result.get("sandbox")
    if not isinstance(raw, dict) or not raw:
        return result
    info: Dict[str, Any] = {}
    for key in _PUBLIC_SANDBOX_FIELDS:
        if key in raw:
            value = raw[key]
            info[key] = value if isinstance(value, (bool, int, float)) else str(value)[:400]
    limits = raw.get("limits")
    if isinstance(limits, dict):
        # Kernel limit values as text ("268435456"), no paths.
        info["limits"] = {str(k)[:40]: str(v)[:80] for k, v in list(limits.items())[:8]}
    out = dict(result)
    out["sandbox"] = info
    return out


def _capability_wait_reason(workspace: Workspace) -> Optional[str]:
    """Why this queued run has no worker, if that is the honest answer.

    The queue only evaluates a worker's capabilities at claim time, so a job
    whose requirements no live worker advertises stays "queued" indefinitely
    and looks like a hang. Reports the *missing* capabilities, computed from
    the live hello records, rather than a generic "still waiting".
    """
    if workspace.status != "queued":
        return None
    store = _store
    if store is None or not workspace.job_id:
        return None
    try:
        from app.backend import sandbox_routes as control

        require = set(WORKSPACE_REQUIRES)
        alive: List[Dict[str, Any]] = []
        import time

        now = time.time()
        for record in control._tokens.list_workers():
            if record.get("revoked"):
                continue
            hello = control._worker_hello.get(record["worker_id"], {})
            seen = hello.get("last_seen")
            if seen and now - seen < 300:
                alive.append(hello)
        if not alive:
            return "no sandbox worker is connected right now; the run starts when one comes online"
        best = max(len(set(h.get("capabilities") or []) & require) for h in alive)
        missing = sorted(require - set().union(
            *[set(h.get("capabilities") or []) for h in alive]))
        if best == len(require):
            # A matching worker exists; the queue is just busy. Not a mismatch.
            return None
        if missing:
            return ("no connected worker advertises "
                    + ", ".join(missing)
                    + "; the run waits for a worker with a per-job kernel cgroup")
        # Each requirement exists somewhere, but not all on one worker: the
        # queue needs a single worker that covers the whole set.
        return ("no single connected worker advertises all of "
                + ", ".join(sorted(require))
                + "; the run waits for one worker that can host a per-job kernel cgroup")
    except Exception:  # noqa: BLE001 - a read must never fail on a status line
        logger.debug("capability wait probe failed", exc_info=True)
        return None


def _workspace_requires() -> List[str]:
    """What a run needs from its worker (copy, so callers cannot mutate it)."""
    return list(WORKSPACE_REQUIRES)


def public_workspace(workspace: Workspace) -> Dict[str, Any]:
    """The JSON shape the browser sees. Never leaks host paths."""
    result = _scrub_result(workspace.result)
    if isinstance(result, dict):
        result = _public_sandbox_info(result)
    out: Dict[str, Any] = {
        "workspace_id": workspace.workspace_id,
        "name": workspace.name,
        "status": workspace.status,
        "file_count": workspace.file_count,
        "command": workspace.command,
        "timeout": workspace.timeout,
        "worker_id": workspace.worker_id,
        "created_at": workspace.created_at,
        "updated_at": workspace.updated_at,
        "error": scrub_host_paths(workspace.error or "") or None,
        "result": result,
    }
    # A run whose capabilities no live worker advertises must say so rather than
    # look like it is about to start. Computed at read time from the live fleet:
    # a worker matching the job later makes the line disappear on its own.
    wait_reason = _capability_wait_reason(workspace)
    if wait_reason:
        out["waiting"] = {"reason": wait_reason, "requires": _workspace_requires()}
    return out


# One in-process window shared by all requests.
_RUN_WINDOW: Optional["_RunWindow"] = None


def get_run_window() -> "_RunWindow":
    global _RUN_WINDOW
    if _RUN_WINDOW is None:
        _RUN_WINDOW = _RunWindow()
    return _RUN_WINDOW


# --------------------------------------------------------------------------- #
# process-wide store (created at app startup, used by routes and the worker)
# --------------------------------------------------------------------------- #

_store: Optional[WorkspaceStore] = None


def init_workspace_store(storage: Any, staging_root: str, queue: Any,
                         tokens: Any) -> WorkspaceStore:
    global _store
    _store = WorkspaceStore(storage, staging_root, queue, tokens)
    return _store


def get_workspace_store() -> Optional[WorkspaceStore]:
    return _store


def kick_sync() -> None:
    """Reconcile once, in the background, right after a worker reports.

    A result arriving is the moment a user is most likely watching a poll; this
    makes the row flip immediately instead of up to ``interval`` later.
    """
    store = _store
    if store is None:
        return

    def run() -> None:
        try:
            store.sync_once()
        except Exception:  # noqa: BLE001 - never raise into a worker response
            logger.exception("workspace sync after result failed")

    threading.Thread(target=run, daemon=True, name="ws-kick").start()
