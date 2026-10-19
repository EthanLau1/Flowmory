from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from flowmory.restore_activation import guard


def _writer_code() -> str:
    return """import sys
from pathlib import Path
from flowmory.hub_service import record_event
root, project = Path(sys.argv[1]), Path(sys.argv[2])
record_event(root, {"tool": "codex", "project_path": str(project), "task": "locked child writer", "event_type": "workflow_observation"})
"""


def _assert_child_waits_for_runtime_lock(
    root: Path, operation: str, *args: str, message: str
) -> None:
    started = root.parent / f"{root.name}-child-started"
    code = f"""import sys
from pathlib import Path
root, started = Path(sys.argv[1]), Path(sys.argv[2])
started.write_text('ready')
{operation}
"""
    with guard(root):
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(root), str(started), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 5
        while not started.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started.exists(), "child did not reach the operation before timeout"
        time.sleep(0.15)
        assert child.poll() is None, message

    stdout, stderr = child.communicate(timeout=10)
    assert child.returncode == 0, stdout + stderr


def test_runtime_guard_is_reentrant_for_nested_services(tmp_path: Path) -> None:
    root = tmp_path / "runtime"
    root.mkdir()
    code = """import sys
from pathlib import Path
from flowmory.restore_activation import guard
root = Path(sys.argv[1])
with guard(root):
    with guard(root):
        (root / 'nested-ok').write_text('ok')
"""

    result = subprocess.run(
        [sys.executable, "-c", code, str(root)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (root / "nested-ok").read_text() == "ok"


def test_canonical_event_writer_waits_for_restore_transaction(tmp_path: Path) -> None:
    root, project = tmp_path / "runtime", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    with guard(root):
        child = subprocess.Popen(
            [sys.executable, "-c", _writer_code(), str(root), str(project)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.15)
        assert child.poll() is None, "CLI writer bypassed the restore transaction lock"

    stdout, stderr = child.communicate(timeout=10)
    assert child.returncode == 0, stdout + stderr
    assert list((root / "raw" / "events" / "inbox").rglob("*.json"))


def test_runner_child_reuses_parent_runtime_lock(tmp_path: Path) -> None:
    from flowmory.runtime_lock import subprocess_options

    root, project = tmp_path / "runtime", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    with guard(root):
        result = subprocess.run(
            [sys.executable, "-c", _writer_code(), str(root), str(project)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **subprocess_options(root),
        )

    assert result.returncode == 0, result.stderr
    assert list((root / "raw" / "events" / "inbox").rglob("*.json"))


def test_handoff_writer_waits_for_restore_transaction(tmp_path: Path) -> None:
    root = tmp_path / "runtime"
    root.mkdir()
    code = """import sys
from pathlib import Path
from flowmory.handoff import create_handoff
create_handoff(Path(sys.argv[1]), project_id='project-a', task_id='task-a',
               objective='Continue', current_state='Restored', source_tool='codex')
"""

    with guard(root):
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(root)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.15)
        assert child.poll() is None, "handoff writer bypassed the restore transaction lock"

    stdout, stderr = child.communicate(timeout=10)
    assert child.returncode == 0, stdout + stderr
    assert list((root / "state" / "handoffs").glob("*.json"))


def test_mcp_read_waits_for_restore_transaction(tmp_path: Path) -> None:
    root = tmp_path / "runtime"
    root.mkdir()
    code = """import io, json, sys
from pathlib import Path
from mcp.flowmory_server import _serve
root = Path(sys.argv[1])
request = {"id": 1, "method": "tools/call", "params": {
    "name": "search_memory", "arguments": {"query": "restored"}}}
_serve(io.StringIO(json.dumps(request) + '\\n'), io.StringIO(), default_root=root)
"""

    with guard(root):
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(root)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.15)
        assert child.poll() is None, "MCP read bypassed the restore transaction lock"

    stdout, stderr = child.communicate(timeout=10)
    assert child.returncode == 0, stdout + stderr


def test_project_page_rebuild_waits_for_restore_transaction(tmp_path: Path) -> None:
    root = tmp_path / "runtime"
    root.mkdir()

    _assert_child_waits_for_runtime_lock(
        root,
        "from flowmory.cli import main\n"
        "sys.argv = ['flowmory', 'hub', 'rebuild-projects', str(root)]\n"
        "main()",
        message="project page rebuild bypassed the restore transaction lock",
    )


def test_privacy_recovery_waits_for_restore_transaction(tmp_path: Path) -> None:
    from flowmory.events import make_event
    from flowmory.inbox import submit_event

    root = tmp_path / "runtime"
    payload = make_event(
        tool="codex",
        project_path=str(root),
        project_id="synthetic-project",
        event_type="verification",
        task="synthetic safe recovery event",
        verification=["safe requeue"],
    )
    rejected = submit_event(root, payload, bucket="rejected", day="2026-10-19")
    rejected.with_suffix(rejected.suffix + ".reason").write_text(
        "privacy: synthetic prior false positive\n", encoding="utf-8"
    )

    _assert_child_waits_for_runtime_lock(
        root,
        "from flowmory.ingest import recover_false_privacy_rejections\n"
        "recover_false_privacy_rejections(root, apply=True)",
        message="privacy recovery bypassed the restore transaction lock",
    )

    assert not rejected.exists()
    assert list((root / "raw" / "events" / "inbox").rglob(f"{payload['event_id']}.json"))


def test_registry_registration_waits_for_restore_transaction(tmp_path: Path) -> None:
    root, project = tmp_path / "runtime", tmp_path / "project"
    root.mkdir()
    project.mkdir()

    _assert_child_waits_for_runtime_lock(
        root,
        "from flowmory.registry import register\n"
        "register(root, sys.argv[3])",
        str(project),
        message="registry registration bypassed the restore transaction lock",
    )

    assert (root / "state" / "projects.json").is_file()


def test_forget_event_waits_for_restore_transaction(tmp_path: Path) -> None:
    from flowmory.events import make_event
    from flowmory.inbox import submit_event

    root = tmp_path / "runtime"
    payload = make_event(
        tool="codex",
        project_path=str(root),
        project_id="synthetic-project",
        event_type="verification",
        task="synthetic event safe to forget",
        verification=["temporary test fixture"],
    )
    event_path = submit_event(root, payload, bucket="processed", day="2026-10-19")

    _assert_child_waits_for_runtime_lock(
        root,
        "from flowmory.forget import forget_event\n"
        "forget_event(root, sys.argv[3])",
        payload["event_id"],
        message="forget operation bypassed the restore transaction lock",
    )

    assert not event_path.exists()
