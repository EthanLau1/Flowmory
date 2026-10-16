"""Real narrow-executor tests; no native host or delivery claims."""

import io
import json
import os
import py_compile
import sys
import tempfile
from pathlib import Path

import pytest

from mcp.demo_executor import DemoExecutor, _serve, validate_source


TEST_SOURCE = """import unittest
from calculator import add
class CalculatorTests(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)
"""


@pytest.fixture
def executor():
    with tempfile.TemporaryDirectory(prefix="flowmory-demo-executor-tests-", dir="/private/tmp") as directory:
        run = Path(directory)
        project = run / "sample_project"
        project.mkdir()
        config = run / "data/state/demo-config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"demo": True, "project_path": str(project)}))
        (project / "calculator.py").write_text("def add(a, b):\n    return a - b\n")
        (project / "test_native_calculator.py").write_text(TEST_SOURCE)
        yield DemoExecutor(project, Path(sys.executable))


def test_actual_failure_then_model_file_fix_produces_actual_pass(executor):
    first = executor.call("demo_run_tests", {})
    assert first["exit_code"] != 0
    assert "FAIL" in first["output"]
    original_test = (executor.project / "test_native_calculator.py").read_bytes()
    result = executor.call("demo_write_file", {"path": "calculator.py", "content": "def add(a, b):\n    return a + b\n"})
    assert result["bytes_written"] > 0
    second = executor.call("demo_run_tests", {})
    assert second["exit_code"] == 0
    assert "OK" in second["output"] and "Ran 1 test" in second["output"]
    assert (executor.project / "test_native_calculator.py").read_bytes() == original_test
    assert second["command"][:4] == [str(executor.python), "-I", "-B", "-X"]
    assert second["command"][4].startswith(f"pycache_prefix={executor.project.parent / 'data'}/demo-pycache-")
    assert second["command"][5:] == ["-m", "unittest", "discover", "-s", str(executor.project), "-p", "test_native_calculator.py"]
    assert not (executor.project / "__pycache__").exists()


def test_existing_same_size_same_timestamp_bytecode_is_never_used(executor):
    source = executor.project / "calculator.py"
    timestamp = source.stat().st_mtime
    cached = Path(py_compile.compile(str(source), doraise=True))
    bytecode = cached.read_bytes()
    executor.call("demo_write_file", {"path": "calculator.py", "content": "def add(a, b):\n    return a + b\n"})
    os.utime(source, (timestamp, timestamp))  # Deliberately reproduce the stale-cache conditions.
    result = executor.call("demo_run_tests", {})
    assert result["exit_code"] == 0 and "Ran 1 test" in result["output"]
    assert cached.read_bytes() == bytecode  # No deletion or rewriting of old project caches.


@pytest.mark.parametrize("name", ["../outside.py", "/private/tmp/secret", "README.md", "calculator.py/../other"])
def test_arbitrary_paths_and_commands_are_rejected(executor, name):
    with pytest.raises(ValueError, match="Only calculator"):
        executor.call("demo_read_file", {"path": name})
    with pytest.raises(ValueError, match="unsupported arguments"):
        executor.call("demo_run_tests", {"command": "arbitrary"})


def test_file_symlinks_and_invalid_demo_marker_are_rejected(executor):
    file = executor.project / "calculator.py"
    original = file.read_text()
    target = executor.project.parent / "outside.py"
    target.write_text(original)
    file.unlink()
    file.symlink_to(target)
    with pytest.raises(ValueError, match="symlinks"):
        executor.call("demo_write_file", {"path": "calculator.py", "content": "pass\n"})
    assert target.read_text() == original
    config = executor.project.parent / "data/state/demo-config.json"
    config.write_text(json.dumps({"demo": False, "project_path": str(executor.project)}))
    with pytest.raises(ValueError, match="authorized demo"):
        executor.call("demo_run_tests", {})


@pytest.mark.parametrize("source", [
    "import os\nos.system('untrusted')",
    "from pathlib import Path\nPath('/private/tmp/file').write_text('x')",
    "open('/private/tmp/private')",
    "eval('1+1')",
    "x = ().__class__",
    "import math\nmath.__dict__",
    "from unittest import main\nmain(module='os')",
    "import unittest\nunittest.main(module='os')",
])
def test_privileged_or_dynamic_code_is_not_written_or_run(executor, source):
    original = (executor.project / "test_native_calculator.py").read_bytes()
    with pytest.raises(ValueError):
        executor.call("demo_write_file", {"path": "test_native_calculator.py", "content": source})
    assert (executor.project / "test_native_calculator.py").read_bytes() == original


def test_standard_module_shadowing_and_large_input_are_rejected(executor):
    (executor.project / "math.py").write_text("raise RuntimeError('shadowed')")
    with pytest.raises(ValueError, match="Unexpected executable module"):
        executor.call("demo_run_tests", {})
    (executor.project / "math.py").unlink()
    with pytest.raises(ValueError, match="32 KB"):
        executor.call("demo_write_file", {"path": "calculator.py", "content": "#" * 32769})


def test_pure_math_and_decimal_syntax_remain_supported():
    validate_source("""import math
from decimal import Decimal
def divide(a: float, b: float) -> float:
    if not math.isfinite(a) or not math.isfinite(b) or b == 0:
        raise ValueError('finite nonzero inputs required')
    return a / b
def decimal_example():
    return Decimal('1.25').quantize(Decimal('0.1'))
""", "calculator.py")


def test_test_process_receives_no_inherited_credentials(executor, monkeypatch):
    import subprocess
    seen = {}
    def run(command, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(command, 0, "synthetic inspection only", "")
    monkeypatch.setenv("SYNTHETIC_SECRET", "not-for-child")
    monkeypatch.setattr(subprocess, "run", run)
    executor.call("demo_run_tests", {})
    assert seen["env"] == {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    assert seen["timeout"] == 30 and "shell" not in seen


def test_stdio_contract_lists_only_three_tools_and_returns_text(executor):
    requests = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "demo_read_file", "arguments": {"path": "calculator.py"}}},
        {"id": 4, "method": "tools/call", "params": {"name": "demo_run_tests", "arguments": {"command": "forbidden"}}},
    ]
    output = io.StringIO()
    _serve(io.StringIO("\n".join(json.dumps(r) for r in requests)), output, executor)
    responses = [json.loads(line) for line in output.getvalue().splitlines()]
    assert len(responses) == 4
    assert {t["name"] for t in responses[1]["result"]["tools"]} == {"demo_read_file", "demo_write_file", "demo_run_tests"}
    content = responses[2]["result"]["content"][0]
    assert content["type"] == "text" and json.loads(content["text"])["path"] == "calculator.py"
    assert responses[3]["result"]["isError"] is True
