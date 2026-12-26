"""Product workspaces: archive safety, command policy, queue→row mirroring.

These are the security-relevant behaviours of the user-facing sandbox surface.
Every case here corresponds to a concrete way an attacker could try to reach
the host: an archive member that escapes, a command that smuggles a binary, a
path that resolves through a symlink, or a workspace belonging to someone else.
"""
import base64
import io
import os
import tarfile
import tempfile
import zipfile

import pytest

from app.backend import workspaces as ws


def _zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buf.getvalue()


def _tar(entries):
    """entries: (name, data, kind) where kind is 'file' or 'symlink'."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name)
            if kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = data
                archive.addfile(info)
                continue
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.unit
@pytest.mark.parametrize("member", [
    "../../etc/passwd", "/etc/cron.d/evil", "a/b/../../../x", "~/x",
])
def test_archive_traversal_is_refused(member):
    destination = tempfile.mkdtemp()
    with pytest.raises(ws.WorkspaceError):
        ws.extract_archive(_zip([(member, "x")]), "evil.zip", destination)
    # A rejected archive is cleaned up, so there is nothing left to list.
    assert not os.path.exists(destination) or os.listdir(destination) == []


@pytest.mark.unit
def test_tar_symlink_is_refused():
    payload = _tar([("link", "/etc/shadow", "symlink")])
    with pytest.raises(ws.WorkspaceError):
        ws.extract_archive(payload, "evil.tar", tempfile.mkdtemp())


@pytest.mark.unit
def test_archive_member_budget():
    payload = _zip([(f"f{i}.txt", "x") for i in range(ws.MAX_ARCHIVE_MEMBERS + 5)])
    with pytest.raises(ws.WorkspaceError):
        ws.extract_archive(payload, "big.zip", tempfile.mkdtemp())


@pytest.mark.unit
def test_valid_archive_unpacks():
    destination = tempfile.mkdtemp()
    count = ws.extract_archive(_zip([("src/main.py", "print(1)")]), "ok.zip", destination)
    assert count == 1
    assert os.path.isfile(os.path.join(destination, "src", "main.py"))


@pytest.mark.unit
@pytest.mark.parametrize("command", [
    "rm -rf /", "/bin/sh -c id", "curl https://evil", "sed -i s/a/b/ f",
    "python -c 'import os; os.system(1)'", "python3 -m http.server",
    "bash -c 'sh'", "python3 a.py && rm b", "python3 a.py; id",
    "python3 a.py | tee x", "python3 $(id)",
])
def test_command_policy_refuses_escapes(command):
    with pytest.raises(ws.WorkspaceError):
        ws.parse_command(command)


@pytest.mark.unit
@pytest.mark.parametrize("command", [
    "python3 main.py", "python3 -m pytest -q", "python3 -m unittest discover",
    "node index.js", "npm test", "go test ./...", "go mod tidy",
    "cargo test", "make", "java -jar app.jar", "sh run.sh",
])
def test_command_policy_allows_project_runs(command):
    assert ws.parse_command(command)[0] in {"python3", "python", "node", "npm",
                                            "go", "cargo", "make", "java", "sh"}


@pytest.mark.unit
@pytest.mark.parametrize("pattern", ["/etc/passwd", "../x", "a/../b"])
def test_artifact_globs_cannot_escape(pattern):
    with pytest.raises(ws.WorkspaceError):
        ws.normalise_artifacts([pattern])


@pytest.mark.unit
def test_workspace_store_scopes_to_owner(tmp_path):
    class FakeQueue:
        def __init__(self):
            self.jobs = []

        def enqueue(self, **kwargs):
            job = type("J", (), {"id": f"job-{len(self.jobs)}", **kwargs})()
            self.jobs.append(job)
            return job

        def cancel(self, job_id):
            return "dropped"

        def discard(self, job_id):
            return True

        def get(self, job_id):
            return None

    class FakeStorage:
        def __init__(self):
            self.rows = {}

        def save_workspace(self, data):
            self.rows[data["workspace_id"]] = dict(data)

        def get_workspace(self, wid):
            return self.rows.get(wid)

        def list_workspaces(self, uid, limit=50):
            return [r for r in self.rows.values() if r["user_id"] == uid][:limit]

        def list_workspaces_by_status(self, statuses):
            return [r for r in self.rows.values() if r["status"] in statuses]

        def delete_workspace(self, wid):
            return bool(self.rows.pop(wid, None))

        def _load_json(self, payload):
            return payload

    storage = FakeStorage()
    queue = FakeQueue()
    store = ws.WorkspaceStore(storage, str(tmp_path), queue, None)
    payload = _zip([("main.py", "print(1)")])
    created = store.create(user_id="alice", name="p", payload=payload, filename="p.zip")
    assert created.file_count == 1
    # A different user sees nothing and cannot run or delete it.
    with pytest.raises(ws.WorkspaceError):
        store.submit_run(created.workspace_id, user_id="mallory",
                         command="python3 main.py", timeout=10, artifacts=None)
    with pytest.raises(ws.WorkspaceError):
        store.delete(created.workspace_id, "mallory")
    # The owner can submit; the job carries the encoded files and no secrets.
    ran = store.submit_run(created.workspace_id, user_id="alice",
                           command="python3 main.py", timeout=10, artifacts=None)
    assert ran.status == "queued"
    job = queue.jobs[-1]
    assert job.tenant_id == "alice" and job.secret_env == []
    assert "main.py" in job.files
    assert base64.b64decode(job.files["main.py"]) == b"print(1)"


@pytest.mark.unit
def test_archive_with_no_regular_files_is_refused(tmp_path):
    class _S:
        rows = {}

        def save_workspace(self, d):
            self.rows[d["workspace_id"]] = d

        def _load_json(self, p):
            return p

    store = ws.WorkspaceStore(_S(), str(tmp_path), None, None)
    # A directory-only archive carries metadata but no files to run.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(zipfile.ZipInfo("dir/"), "")
    with pytest.raises(ws.WorkspaceError):
        store.create(user_id="alice", name="e", payload=buf.getvalue(), filename="e.zip")


@pytest.mark.unit
def test_workspace_job_requires_the_capabilities_it_relies_on(tmp_path):
    """A workspace ships files and expects artifacts+reset; the job says so.

    The queue only hands it to a worker advertising those, so an offline or
    artifact-less worker never claims a workspace job and fails it.
    """
    class FakeQueue:
        def __init__(self):
            self.jobs = []

        def enqueue(self, **kwargs):
            self.jobs.append(kwargs)
            return type("J", (), {"id": "job-1"})()

    class _S:
        rows = {}

        def save_workspace(self, d):
            self.rows[d["workspace_id"]] = d

        def get_workspace(self, wid):
            return self.rows.get(wid)

        def list_workspaces(self, uid, limit=50):
            return []

        def _load_json(self, p):
            return p

    store = ws.WorkspaceStore(_S(), str(tmp_path), FakeQueue(), None)
    created = store.create(user_id="alice", name="p",
                           payload=_zip([("main.py", "print(1)")]), filename="p.zip")
    store.submit_run(created.workspace_id, user_id="alice",
                     command="python3 main.py", timeout=10, artifacts=None)
    job_kwargs = store.queue.jobs[-1]
    # Every requirement the product's promise depends on is declared, including
    # the per-job kernel cgroup: without it the worker could only offer rlimits.
    assert set(job_kwargs["requires"]) == set(ws.WORKSPACE_REQUIRES)
    assert "cgroup-limits" in job_kwargs["requires"]
    assert "network" not in job_kwargs["requires"]


class _QuotaStorage:
    """Minimal storage with the per-user counter the quota uses."""

    def __init__(self, rows=None):
        self.rows = rows or {}
        self.counts = {}

    def count_user_workspaces(self, user_id, statuses=None):
        return self.counts.get(user_id, 0)

    def save_workspace(self, d):
        self.rows[d["workspace_id"]] = d

    def get_workspace(self, wid):
        return self.rows.get(wid)

    def list_workspaces(self, uid, limit=50):
        return []

    def list_workspaces_by_status(self, statuses):
        return []

    def delete_workspace(self, wid):
        return bool(self.rows.pop(wid, None))

    def _load_json(self, p):
        return p


class _QuotaQueue:
    def __init__(self, active=0):
        self.active = active
        self.jobs = []

    def enqueue(self, **kwargs):
        self.jobs.append(kwargs)
        return type("J", (), {"id": "j1"})()

    def tenant_active_count(self, tenant_id):
        return self.active

    def cancel(self, job_id):
        return "dropped"

    def discard(self, job_id):
        return True

    def get(self, job_id):
        return None


@pytest.mark.unit
def test_workspace_count_quota_is_enforced(tmp_path, monkeypatch):
    monkeypatch.setattr(ws, "MAX_WORKSPACES_PER_USER", 3)
    storage = _QuotaStorage()
    store = ws.WorkspaceStore(storage, str(tmp_path), _QuotaQueue(), None)
    storage.counts["alice"] = 3
    with pytest.raises(ws.WorkspaceError) as exc:
        store.create(user_id="alice", name="p", payload=_zip([("a", "x")]),
                     filename="p.zip")
    assert "limit reached" in str(exc.value)
    # Another user is unaffected.
    storage.counts["bob"] = 0
    created = store.create(user_id="bob", name="p", payload=_zip([("a", "x")]),
                           filename="p.zip")
    assert created.user_id == "bob"


@pytest.mark.unit
def test_active_run_quota_is_enforced(tmp_path, monkeypatch):
    monkeypatch.setattr(ws, "MAX_ACTIVE_RUNS_PER_USER", 1)
    storage = _QuotaStorage()
    queue = _QuotaQueue(active=1)
    store = ws.WorkspaceStore(storage, str(tmp_path), queue, None)
    created = store.create(user_id="alice", name="p",
                           payload=_zip([("main.py", "print(1)")]), filename="p.zip")
    with pytest.raises(ws.WorkspaceError) as exc:
        store.submit_run(created.workspace_id, user_id="alice",
                         command="python3 main.py", timeout=10, artifacts=None)
    assert "too many runs in flight" in str(exc.value)


@pytest.mark.unit
def test_daily_run_window_is_enforced(tmp_path, monkeypatch):
    monkeypatch.setattr(ws, "MAX_ACTIVE_RUNS_PER_USER", 0)
    monkeypatch.setattr(ws, "MAX_RUNS_PER_DAY_PER_USER", 2)
    storage = _QuotaStorage()
    store = ws.WorkspaceStore(storage, str(tmp_path), _QuotaQueue(), None)
    created = store.create(user_id="carol", name="p",
                           payload=_zip([("main.py", "print(1)")]), filename="p.zip")
    window = ws.get_run_window()
    window._events.clear()
    for _ in range(2):
        # A finished run leaves the row "done", so the next submission is allowed.
        row = storage.get_workspace(created.workspace_id)
        row["status"] = "done"
        store.submit_run(created.workspace_id, user_id="carol",
                         command="python3 main.py", timeout=10, artifacts=None)
    storage.get_workspace(created.workspace_id)["status"] = "done"
    with pytest.raises(ws.WorkspaceError) as exc:
        store.submit_run(created.workspace_id, user_id="carol",
                         command="python3 main.py", timeout=10, artifacts=None)
    assert "daily run limit" in str(exc.value)


@pytest.mark.unit
def test_public_workspace_scrubs_host_paths():
    """The browser must not learn the deployment layout.

    Worker stdout, staging errors and artifact text can carry
    /srv/agent-sandbox, /var/lib/typomaster or /opt/typomaster paths; the JSON
    the user sees replaces them with <path>.
    """
    result = {
        "ok": False,
        "stdout": "Permission denied: '/srv/agent-sandbox/work/w/main.py'",
        "stderr": "File \"/var/lib/typomaster/sandbox/queue.json\"",
        "artifacts": {
            "out.txt": {"text": "/srv/agent-sandbox/work/w/out.txt"},
            "bad": {"error": "/opt/typomaster/data/x"},
        },
    }
    workspace = ws.Workspace(workspace_id="w", user_id="u", name="p",
                             status="failed", command="python3 x.py",
                             error="/opt/typomaster/data/sandbox/workspaces/e2e/w: denied",
                             result=result)
    public = ws.public_workspace(workspace)
    rendered = str(public)
    for host_prefix in ("/srv/agent-sandbox", "/var/lib/typomaster", "/opt/typomaster"):
        assert host_prefix not in rendered
    assert "<path>" in public["error"]


@pytest.mark.unit
def test_workspace_job_cleans_up_its_worker_dir(tmp_path):
    """Open-to-all means the worker disk must not accumulate one dir per run."""
    storage = _QuotaStorage()
    queue = _QuotaQueue()
    store = ws.WorkspaceStore(storage, str(tmp_path), queue, None)
    created = store.create(user_id="alice", name="p",
                           payload=_zip([("main.py", "print(1)")]), filename="p.zip")
    store.submit_run(created.workspace_id, user_id="alice",
                     command="python3 main.py", timeout=10, artifacts=None)
    assert queue.jobs, "no job was enqueued"
    assert queue.jobs[-1]["policy"].get("cleanup_work_dir") is True


@pytest.mark.unit
def test_delete_of_a_running_job_signals_cancel_instead_of_dropping_it(tmp_path):
    """Measured in production: deleting a workspace whose job was leased dropped
    the job from the queue, so the worker's report hit a 404 five times and its
    work dir was never cleaned. A leased job must be *cancelled*, not discarded."""
    from dataclasses import dataclass, field
    from typing import Any, Dict

    @dataclass
    class _Job:
        id: str
        argv: list = field(default_factory=list)
        policy: Dict[str, Any] = field(default_factory=dict)
        env: Dict[str, Any] = field(default_factory=dict)
        work_subdir: str = ""
        artifacts: list = field(default_factory=list)
        files: Dict[str, str] = field(default_factory=dict)
        tenant_id: str = ""
        agent_type: str = "shell"
        secret_env: list = field(default_factory=list)
        requires: list = field(default_factory=list)
        lease_seconds: float = 60.0

    class Queue:
        def __init__(self, outcome):
            self.outcome = outcome
            self.cancelled = []
            self.discarded = []
            self.jobs = []

        def enqueue(self, **kwargs):
            job = _Job(id=f"job-{len(self.jobs)}", **kwargs)
            self.jobs.append(job)
            return job

        def cancel(self, job_id):
            self.cancelled.append(job_id)
            return self.outcome

        def discard(self, job_id):
            self.discarded.append(job_id)
            return True

        def get(self, job_id):
            return None

    class Storage:
        def __init__(self):
            self.rows = {}

        def save_workspace(self, data):
            self.rows[data["workspace_id"]] = dict(data)

        def get_workspace(self, wid):
            return self.rows.get(wid)

        def delete_workspace(self, wid):
            return bool(self.rows.pop(wid, None))

        def _load_json(self, payload):
            return payload

    # A leased job: the worker is executing it right now.
    queue = Queue(outcome="signalled")
    store = ws.WorkspaceStore(Storage(), str(tmp_path), queue, None)
    created = store.create(user_id="alice", name="p",
                           payload=_zip([("main.py", "print(1)")]),
                           filename="p.zip")
    ran = store.submit_run(created.workspace_id, user_id="alice",
                           command="python3 main.py", timeout=10, artifacts=None)
    job_id = ran.job_id
    store.delete(created.workspace_id, "alice")
    assert queue.cancelled == [job_id]
    # Not discarded: dropping it is exactly what produced the 404 retries.
    assert queue.discarded == []

    # A queued job nobody holds can still be dropped outright.
    queue2 = Queue(outcome="dropped")
    store2 = ws.WorkspaceStore(Storage(), str(tmp_path), queue2, None)
    created2 = store2.create(user_id="alice", name="p",
                             payload=_zip([("main.py", "print(1)")]),
                             filename="p.zip")
    ran2 = store2.submit_run(created2.workspace_id, user_id="alice",
                             command="python3 main.py", timeout=10, artifacts=None)
    store2.delete(created2.workspace_id, "alice")
    assert queue2.discarded == [ran2.job_id]


@pytest.mark.unit
def test_upload_is_refused_when_the_disk_is_nearly_full(tmp_path, monkeypatch):
    monkeypatch.setattr(ws, "MIN_FREE_BYTES_FOR_UPLOAD", 10**15)

    class Queue:
        jobs = []

        def enqueue(self, **kwargs):
            return type("J", (), {"id": "j"})()

        def cancel(self, job_id):
            return "dropped"

        def discard(self, job_id):
            return True

        def get(self, job_id):
            return None

    class Storage:
        counts = {}

        def count_user_workspaces(self, uid, statuses=None):
            return self.counts.get(uid, 0)

        def save_workspace(self, data):
            pass

        def get_workspace(self, wid):
            return None

        def _load_json(self, payload):
            return payload

    store = ws.WorkspaceStore(Storage(), str(tmp_path), Queue(), None)
    with pytest.raises(ws.WorkspaceError) as exc:
        store.create(user_id="alice", name="p", payload=_zip([("a", "x")]),
                     filename="p.zip")
    assert "out of storage" in str(exc.value)


@pytest.mark.unit
def test_rows_round_trip_the_error_and_cancel_flag(tmp_path):
    """A failure reason must survive a reload.

    The store writes ``error`` under the column ``error_text``; the row
    mapping used to read back ``row.get("error")``, so every message the user
    saw at failure time vanished on the next read (the page showed a bare
    "failed" with the stderr collapsed). The cancel flag had the same bug.
    """
    class Storage:
        rows = {}

        def save_workspace(self, data):
            self.rows[data["workspace_id"]] = dict(data)

        def get_workspace(self, wid):
            row = self.rows.get(wid)
            if not row:
                return None
            # Mirror what MySQL returns: the column names, not the dataclass.
            return {
                "workspace_id": row["workspace_id"],
                "user_id": row["user_id"],
                "name": row.get("name") or "",
                "status": row.get("status") or "created",
                "job_id": row.get("job_id") or "",
                "worker_id": row.get("worker_id"),
                "file_count": row.get("file_count") or 0,
                "command": row.get("command") or "",
                "timeout": row.get("timeout") or 300,
                "cancel_requested": row.get("cancel_requested") or False,
                "result_json": row.get("result"),
                "error_text": row.get("error"),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

        def _load_json(self, payload):
            return payload

    store = ws.WorkspaceStore(Storage(), str(tmp_path), None, None)
    made = store.create(user_id="alice", name="p",
                        payload=_zip([("a.py", "print(1)")]), filename="p.zip")
    made.status = "failed"
    made.error = "the job was lost (queue pruned it); run it again"
    made.cancel_requested = True
    store.save(made)
    reloaded = store.get(made.workspace_id)
    assert reloaded.error == made.error
    assert reloaded.cancel_requested is True
    assert ws.public_workspace(reloaded)["error"] == made.error


@pytest.mark.unit
def test_archive_over_the_job_input_budget_is_refused_at_upload(tmp_path):
    """The run body ships the unpacked tree; refuse at upload, not per run.

    Measured: a 5.5 MB text tree (11 kB gzipped, accepted by the 8 MB upload
    cap) was created, then every run failed with "input file 'big.txt' is too
    large" because the worker's per-job input budget is 4 MB.
    """
    class Queue:
        jobs = []

        def enqueue(self, **kwargs):
            return type("J", (), {"id": "j"})()

        def cancel(self, job_id):
            return "dropped"

        def discard(self, job_id):
            return True

        def get(self, job_id):
            return None

    class Storage:
        rows = {}

        def count_user_workspaces(self, uid, statuses=None):
            return 0

        def save_workspace(self, data):
            self.rows[data["workspace_id"]] = data

        def get_workspace(self, wid):
            return self.rows.get(wid)

        def _load_json(self, payload):
            return payload

    store = ws.WorkspaceStore(Storage(), str(tmp_path), Queue(), None)
    # Two members under the per-file cap but over the total: exercises the
    # cumulative budget rather than the single-member shortcut.
    half = "x" * 2_200_000
    payload = _zip([("a.txt", half), ("b.txt", half)])
    with pytest.raises(ws.WorkspaceError) as exc:
        store.create(user_id="alice", name="p", payload=payload, filename="p.zip")
    assert "allowed size" in str(exc.value)
    # The generic archive helper keeps the 32 MB cap for other callers.
    assert ws.MAX_ARCHIVE_UNPACKED_BYTES >= 32 * 1024 * 1024


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["zip", "tar"])
def test_a_rejected_archive_leaves_nothing_on_disk(tmp_path, kind, monkeypatch):
    """Measured: a zip over the member cap left 50 files staged before raising.

    ``create`` cleans the staging dir on error, but ``extract_archive`` is a
    reusable helper and the cleanup belongs at the point of failure.
    """
    monkeypatch.setattr(ws, "MAX_ARCHIVE_MEMBERS", 50)
    members = [(f"f{i}.txt", "x") for i in range(60)]
    payload = _zip(members) if kind == "zip" else _tar(
        [(name, data.encode(), "file") for name, data in members])
    destination = str(tmp_path / "stage")
    with pytest.raises(ws.WorkspaceError):
        ws.extract_archive(payload, f"big.{kind}", destination,
                           max_unpacked=10**9)
    assert not os.path.exists(destination)


@pytest.mark.unit
def test_control_plane_capability_set_mirrors_the_sandbox_protocol():
    """The routing set must equal the worker's closed set, not a superset.

    The control plane keeps the list as data (it does not import the worker
    package), so nothing stops the two drifting. A capability the protocol adds
    but the control plane does not know means a job can never be routed to the
    worker that has it; the reverse means a job can request something no worker
    can ever advertise and wait forever. Requiring cgroup-limits on every
    workspace run makes that failure mode a hang for every user, so the mirror
    is asserted here rather than trusted.
    """
    from app.backend import sandbox_control as sc
    from agent_sandbox import capabilities as worker_caps

    assert sc.KNOWN_CAPABILITIES == frozenset(worker_caps.CAPABILITIES)
    assert "cgroup-limits" in sc.KNOWN_CAPABILITIES
    # The worker only advertises the cgroup capability when a kernel cgroup is
    # actually usable there; the name must still be in the protocol's closed set.
    advertised = worker_caps.worker_capabilities(
        sandbox_available=True, allow_network=False, cgroup_isolated=True)
    assert "cgroup-limits" in advertised
    assert "network" not in advertised
    # Not advertised when the kernel box is unusable, which is what makes the
    # workspace job wait instead of silently running with rlimits only.
    assert "cgroup-limits" not in worker_caps.worker_capabilities(
        sandbox_available=True, allow_network=False, cgroup_isolated=False)


@pytest.mark.unit
def test_routing_requires_the_cgroup_capability():
    """A worker without a per-job cgroup never receives a workspace job.

    ``satisfies`` is the gate the queue uses; a worker advertising every other
    requirement but not ``cgroup-limits`` must not match, or the product would
    silently fall back to the rlimit-only execution it deliberately rejects.
    """
    from app.backend import sandbox_control as sc

    requires = list(ws.WORKSPACE_REQUIRES)
    assert "cgroup-limits" in requires
    full = [c for c in requires if c != "cgroup-limits"]
    assert sc.satisfies(full, requires) is False
    assert sc.satisfies(full + ["cgroup-limits"], requires) is True


@pytest.mark.unit
def test_queued_run_without_a_matching_worker_says_why(tmp_path, monkeypatch):
    """A run no live worker can take must not look like it is about to start."""
    from app.backend import sandbox_routes as sr

    class _S:
        rows = {}

        def save_workspace(self, d):
            self.rows[d["workspace_id"]] = d

        def get_workspace(self, wid):
            return self.rows.get(wid)

    class _Q:
        def enqueue(self, **kwargs):
            return type("J", (), {"id": "job-wait"})()

    monkeypatch.setattr(ws, "_store",
                        ws.WorkspaceStore(_S(), str(tmp_path), _Q(), None))
    sr._tokens = __import__(
        "app.backend.sandbox_control", fromlist=["x"]).RunnerTokenStore()
    sr._worker_hello = {}

    workspace = ws.Workspace(workspace_id="w", user_id="u", name="p",
                             status="queued", job_id="job-wait",
                             command="python3 main.py")
    public = ws.public_workspace(workspace)
    assert "waiting" in public
    assert "no sandbox worker is connected" in public["waiting"]["reason"]
    assert public["waiting"]["requires"] == list(ws.WORKSPACE_REQUIRES)


@pytest.mark.unit
def test_a_worker_without_the_cgroup_capability_is_named_as_the_blocker(tmp_path,
                                                                       monkeypatch):
    """When the only worker lacks cgroup-limits, the page names that capability."""
    import time

    from app.backend import sandbox_control as sc
    from app.backend import sandbox_routes as sr

    class _S:
        rows = {}

    monkeypatch.setattr(ws, "_store", ws.WorkspaceStore(_S(), str(tmp_path), None, None))
    tokens = sc.RunnerTokenStore()
    record = tokens.list_workers()[0] if tokens.list_workers() else None
    if record is None:
        tokens.issue("rlim-worker")
        record = tokens.list_workers()[-1]
    sr._tokens = tokens
    sr._worker_hello = {record["worker_id"]: {
        "last_seen": time.time(),
        "capabilities": ["sandbox", "files", "artifacts", "reset"],
    }}

    workspace = ws.Workspace(workspace_id="w", user_id="u", name="p",
                             status="queued", job_id="job-1")
    reason = ws.public_workspace(workspace)["waiting"]["reason"]
    assert "cgroup-limits" in reason
    # The other requirements are present, so only the missing one is reported.
    assert "reset" not in reason


@pytest.mark.unit
def test_a_busy_queue_on_a_matching_worker_is_not_called_a_mismatch(tmp_path,
                                                                   monkeypatch):
    """Waiting for a free slot is normal; only a capability gap is an error."""
    import time

    from app.backend import sandbox_control as sc
    from app.backend import sandbox_routes as sr

    class _S:
        rows = {}

    monkeypatch.setattr(ws, "_store", ws.WorkspaceStore(_S(), str(tmp_path), None, None))
    tokens = sc.RunnerTokenStore()
    tokens.issue("full-worker")
    record = tokens.list_workers()[-1]
    sr._tokens = tokens
    sr._worker_hello = {record["worker_id"]: {
        "last_seen": time.time(),
        "capabilities": list(ws.WORKSPACE_REQUIRES),
    }}
    workspace = ws.Workspace(workspace_id="w", user_id="u", name="p",
                             status="queued", job_id="job-1")
    assert "waiting" not in ws.public_workspace(workspace)


@pytest.mark.unit
def test_a_finished_run_stores_the_sandbox_lifecycle(tmp_path):
    """The row keeps the signed sandbox blob (cgroup on/off, released, limits)."""
    blob = {"id": "job-9f", "cgroup": True, "reason": "", "released": True,
            "oom_killed": False, "leftover_killed": False,
            "work_dir": "worker-job-9f",
            "limits": {"memory.max": "1073741824", "pids.max": "136"}}

    class _Job:
        state = "done"
        worker_id = "w1"
        result = {"ok": True, "returncode": 0, "stdout": "hi", "stderr": "",
                  "sandboxed": True, "artifacts": {}, "sandbox": blob}
        receipt = {"verified": True, "problems": []}

    class _Q:
        def get(self, job_id):
            return _Job()

    class _S:
        rows = {}

        def save_workspace(self, d):
            self.rows[d["workspace_id"]] = d

        def list_workspaces_by_status(self, statuses):
            return [r for r in self.rows.values() if r["status"] in statuses]

        def _load_json(self, p):
            return p

    storage = _S()
    store = ws.WorkspaceStore(storage, str(tmp_path), _Q(), None)
    workspace = ws.Workspace(workspace_id="w", user_id="u", name="p",
                             status="running", job_id="job-1")
    store.save(workspace)
    assert store.sync_once() == 1
    stored = storage.rows["w"]
    assert stored["status"] == "done"
    info = stored["result"]["sandbox"]
    assert info["cgroup"] is True and info["released"] is True
    assert info["limits"]["memory.max"] == "1073741824"
    # A rogue worker's oversized blob is capped before it reaches the row.
    oversized = {"cgroup": True, "reason": "x" * 5000, "junk": ["y" * 500] * 40}
    assert len(ws._bounded_sandbox(oversized)["reason"]) == 400
    assert len(ws._bounded_sandbox(oversized)["junk"]) == 16


@pytest.mark.unit
def test_the_browser_never_sees_host_names_from_the_sandbox_blob():
    """The public blob drops the cgroup id and work-dir name, keeps the verdict."""
    result = {"sandbox": {"id": "job-abc", "work_dir": "worker-job-abc",
                          "cgroup": True,
                          "reason": "cannot create cgroup /sys/fs/cgroup/x: denied",
                          "released": True, "limits": {"memory.max": "1073741824"}}}
    public = ws.public_workspace(ws.Workspace(workspace_id="w", user_id="u",
                                              name="p", status="done",
                                              result=result))
    info = public["result"]["sandbox"]
    assert "id" not in info and "work_dir" not in info
    assert info["cgroup"] is True and info["released"] is True
    rendered = str(public)
    assert "job-abc" not in rendered and "worker-job" not in rendered


@pytest.mark.unit
def test_two_workers_each_with_half_the_capabilities_do_not_match(tmp_path,
                                                                  monkeypatch):
    """Requirements must all sit on *one* worker, not across the fleet."""
    import time

    from app.backend import sandbox_control as sc
    from app.backend import sandbox_routes as sr

    class _S:
        rows = {}

    monkeypatch.setattr(ws, "_store", ws.WorkspaceStore(_S(), str(tmp_path), None, None))
    tokens = sc.RunnerTokenStore()
    for label in ("sandbox-only", "files-only"):
        tokens.issue(label)
    records = tokens.list_workers()
    a, b = records[-2]["worker_id"], records[-1]["worker_id"]
    now = time.time()
    sr._tokens = tokens
    # Between them the two workers cover every requirement, but neither one
    # alone does: one lacks the cgroup box, the other is not a sandbox at all.
    sr._worker_hello = {
        a: {"last_seen": now, "capabilities": ["sandbox", "files", "artifacts", "reset"]},
        b: {"last_seen": now, "capabilities": ["cgroup-limits"]},
    }
    workspace = ws.Workspace(workspace_id="w", user_id="u", name="p",
                             status="queued", job_id="job-1")
    reason = ws.public_workspace(workspace)["waiting"]["reason"]
    assert "no single connected worker" in reason
