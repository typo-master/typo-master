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
    assert os.listdir(destination) == []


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
    assert set(["sandbox", "files", "artifacts", "reset"]) <= set(job_kwargs["requires"])
    assert "network" not in job_kwargs["requires"]
