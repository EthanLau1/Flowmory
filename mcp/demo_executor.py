"""Three narrow MCP tools for the temporary calculator native-host demo.

This environment-specific channel is not a general product executor or a
Python sandbox. Only bounded, AST-whitelisted calculator and unittest source
is executed. Native host trust and workspace sandbox settings stay unchanged.
No shell, personal configuration, arbitrary command, or proof receipt exists.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

FILES = frozenset({"calculator.py", "test_native_calculator.py"})
MAX_BYTES = 32768
SAFE_BUILTINS = {"abs", "round", "int", "float", "str", "bool", "len", "sum", "min", "max",
                 "all", "any", "range", "enumerate", "zip", "sorted", "list", "tuple", "dict", "set",
                 "isinstance", "ValueError", "ZeroDivisionError", "TypeError", "ArithmeticError"}
MATH = {"isfinite", "isnan", "isinf", "isclose", "sqrt", "floor", "ceil", "trunc", "fabs", "copysign",
        "nan", "inf", "pi", "e"}
ASSERTIONS = {"assertEqual", "assertNotEqual", "assertAlmostEqual", "assertTrue", "assertFalse",
              "assertRaises", "assertRaisesRegex", "assertIs", "assertIsNone", "assertIsNotNone",
              "assertIn", "assertNotIn", "assertGreater", "assertGreaterEqual", "assertLess", "assertLessEqual"}
DECIMAL_METHODS = {"quantize", "normalize", "is_finite", "is_nan", "is_infinite", "sqrt"}
FORBIDDEN_NAMES = {"open", "eval", "exec", "compile", "globals", "locals", "getattr", "setattr",
                   "delattr", "vars", "dir", "input", "help", "breakpoint", "type", "object", "super",
                   "classmethod", "staticmethod", "property", "builtins", "os", "sys", "subprocess",
                   "pathlib", "socket", "io", "importlib"}
NODES = {
    ast.Module, ast.Import, ast.ImportFrom, ast.alias, ast.FunctionDef, ast.arguments, ast.arg,
    ast.ClassDef, ast.Return, ast.If, ast.Raise, ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign,
    ast.Assert, ast.With, ast.withitem, ast.For, ast.Break, ast.Continue, ast.Pass, ast.Try, ast.ExceptHandler,
    ast.ListComp, ast.GeneratorExp, ast.comprehension, ast.List, ast.Tuple, ast.Set, ast.Dict,
    ast.Name, ast.Load, ast.Store, ast.Constant, ast.Call, ast.keyword, ast.Attribute, ast.BinOp,
    ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Subscript, ast.Slice,
    ast.JoinedStr, ast.FormattedValue, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
    ast.Pow, ast.USub, ast.UAdd, ast.And, ast.Or, ast.Not, ast.Eq, ast.NotEq, ast.Lt, ast.LtE,
    ast.Gt, ast.GtE, ast.Is, ast.IsNot, ast.In, ast.NotIn, ast.BitOr,
}


def validate_source(source: str, filename: str) -> None:
    """Reject everything outside the small demo's pure calculation grammar."""
    tree = ast.parse(source, filename=filename)
    names = set(SAFE_BUILTINS)
    modules = {"math": MATH, "unittest": {"TestCase", "main"}, "decimal": {"Decimal"}}
    aliases: dict[str, set[str]] = {}
    unittest_main_names: set[str] = set()
    for node in ast.walk(tree):
        if type(node) not in NODES:
            raise ValueError(f"Unsupported demo syntax: {type(node).__name__}")
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            if node.name.startswith("_") or node.name in FORBIDDEN_NAMES or node.decorator_list:
                raise ValueError("Private, privileged, or decorated definitions are unsupported")
            names.add(node.name)
        if isinstance(node, ast.Name) and (node.id in FORBIDDEN_NAMES or
                                         node.id.startswith("_") and node.id != "__name__"):
            raise ValueError("Privileged names are unsupported")
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in modules:
                    raise ValueError("Only math, decimal, and unittest imports are supported")
                aliases[alias.asname or alias.name] = modules[alias.name]
        if isinstance(node, ast.ImportFrom):
            allowed = modules.get(node.module or "", set())
            if node.level or node.module == "calculator" and filename != "test_native_calculator.py":
                raise ValueError("Invalid calculator import")
            for alias in node.names:
                if alias.name == "*" or (node.module != "calculator" and alias.name not in allowed):
                    raise ValueError("Unsupported demo import")
                if alias.name.startswith("_") or (alias.asname or alias.name) in FORBIDDEN_NAMES:
                    raise ValueError("Invalid import alias")
                names.add(alias.asname or alias.name)
                if node.module == "unittest" and alias.name == "main":
                    unittest_main_names.add(alias.asname or alias.name)
    def attribute_allowed(node: ast.Attribute) -> bool:
        if not isinstance(node.ctx, ast.Load) or node.attr.startswith("_"):
            return False
        if isinstance(node.value, ast.Name):
            return node.attr in (ASSERTIONS if node.value.id == "self" else aliases.get(node.value.id, set()))
        return (node.attr in DECIMAL_METHODS and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name) and node.value.func.id == "Decimal")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and not attribute_allowed(node):
            raise ValueError("Only fixed math, Decimal, and unittest assertion attributes are supported")
        if isinstance(node, ast.ClassDef):
            if filename != "test_native_calculator.py" or len(node.bases) != 1 or node.keywords:
                raise ValueError("Only unittest test classes are supported")
            base = node.bases[0]
            if not (isinstance(base, ast.Name) and base.id == "TestCase" or
                    isinstance(base, ast.Attribute) and base.attr == "TestCase"):
                raise ValueError("Only unittest TestCase inheritance is supported")
        if isinstance(node, ast.Call):
            if not (isinstance(node.func, ast.Name) and node.func.id in names or
                    isinstance(node.func, ast.Attribute) and attribute_allowed(node.func)):
                raise ValueError("Dynamic function calls are unsupported")
            if (isinstance(node.func, ast.Attribute) and node.func.attr == "main" or
                    isinstance(node.func, ast.Name) and node.func.id in unittest_main_names) and (node.args or node.keywords):
                raise ValueError("unittest.main arguments are unsupported")


class DemoExecutor:
    def __init__(self, project: Path, python: Path):
        self.project = Path(project).resolve()
        self.python = Path(os.path.abspath(python))  # Preserve installed venv symlink entrypoint.
        if not self.python.is_file() or not os.access(self.python, os.X_OK):
            raise ValueError("An explicit executable installed Python is required")
        self._check_project()

    def _check_project(self) -> None:
        if not self.project.is_dir() or not self.project.is_relative_to(Path("/private/tmp")):
            raise ValueError("Project must be a temporary demo under /private/tmp")
        config = self.project.parent / "data/state/demo-config.json"
        if config.is_symlink() or not config.resolve().is_relative_to(self.project.parent):
            raise ValueError("Demo configuration cannot reference external state")
        data = json.loads(config.read_text(encoding="utf-8"))
        if data.get("demo") is not True or data.get("project_path") != str(self.project):
            raise ValueError("Project is not the authorized demo")
        # unittest adds its discovery directory to sys.path. Reject local
        # Python packages/extensions which could shadow permitted stdlib imports.
        for path in self.project.rglob("*"):
            if path.suffix in {".py", ".so", ".pyd", ".pyc"}:
                if path.parent == self.project and path.name in FILES | {"test_calculator.py"}:
                    continue
                if path.parent.name == "__pycache__" and path.parent.parent == self.project and path.suffix == ".pyc":
                    continue
                raise ValueError("Unexpected executable module in the demo project")

    def _file(self, name: str) -> Path:
        self._check_project()
        if name not in FILES:
            raise ValueError("Only calculator.py and test_native_calculator.py are allowed")
        path = self.project / name
        if path.is_symlink():
            raise ValueError("Demo files must not be symlinks")
        return path

    def call(self, name: str, arguments: dict) -> dict:
        required = {"demo_read_file": {"path"}, "demo_write_file": {"path", "content"}, "demo_run_tests": set()}
        if name not in required or not isinstance(arguments, dict) or set(arguments) != required[name]:
            raise ValueError("Unknown tool or unsupported arguments")
        if name != "demo_run_tests":
            path = self._file(arguments["path"])
            if name == "demo_read_file":
                if path.stat().st_size > MAX_BYTES:
                    raise ValueError("Demo files are limited to 32 KB")
                return {"path": path.name, "content": path.read_text(encoding="utf-8")}
            content = arguments["content"]
            if not isinstance(content, str) or len(content.encode()) > MAX_BYTES:
                raise ValueError("Demo files are limited to 32 KB")
            validate_source(content, path.name)
            path.write_text(content, encoding="utf-8")
            return {"path": path.name, "bytes_written": len(content.encode())}
        for file in FILES:
            path = self._file(file)
            if path.stat().st_size > MAX_BYTES:
                raise ValueError("Demo files are limited to 32 KB")
            validate_source(path.read_text(encoding="utf-8"), file)
        # -B stops writes but still reads old bytecode. A fresh lookup prefix
        # also avoids stale same-second, same-size source caches without
        # deleting anything in the project or touching global Python caches.
        with tempfile.TemporaryDirectory(prefix="demo-pycache-", dir=self.project.parent / "data") as cache:
            command = [str(self.python), "-I", "-B", "-X", f"pycache_prefix={cache}",
                       "-m", "unittest", "discover", "-s", str(self.project), "-p", "test_native_calculator.py"]
            try:
                result = subprocess.run(command, cwd=self.project, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                                        capture_output=True, text=True, timeout=30)
            except subprocess.TimeoutExpired as exc:
                output = exc.stdout or b""
                if isinstance(output, bytes):
                    output = output.decode("utf-8", errors="replace")
                return {"command": command, "exit_code": None, "output": output[:MAX_BYTES], "status": "timeout"}
        return {"command": command, "exit_code": result.returncode,
                "output": (result.stdout + result.stderr)[:MAX_BYTES]}


TOOLS = [
    {"name": "demo_read_file", "description": "Read one of the two authorized fictional calculator files.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "enum": sorted(FILES)}}, "required": ["path"], "additionalProperties": False}},
    {"name": "demo_write_file", "description": "Write bounded pure calculator or unittest source; unsupported Python is rejected.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "enum": sorted(FILES)}, "content": {"type": "string", "maxLength": MAX_BYTES}}, "required": ["path", "content"], "additionalProperties": False}},
    {"name": "demo_run_tests", "description": "Run only the demo unittest file using the fixed installed interpreter and clean environment.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
]


def _serve(stream_in, stream_out, executor: DemoExecutor) -> None:
    for line in stream_in:
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("Expected a JSON-RPC object")
            request_id = request.get("id")
            method, params = request.get("method"), request.get("params") or {}
            if method == "notifications/initialized":
                continue
            if method == "initialize":
                result = {"protocolVersion": params.get("protocolVersion", "2024-11-05"),
                          "capabilities": {"tools": {}}, "serverInfo": {"name": "flowmory-demo-executor", "version": "0.1"}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                try:
                    payload = executor.call(params.get("name"), params.get("arguments") or {})
                    result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}
                except (ValueError, OSError, SyntaxError) as exc:
                    result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
            else:
                raise ValueError("Unsupported MCP method")
            response = {"jsonrpc": "2.0", "id": request_id, "result": result}
        except (ValueError, TypeError) as exc:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32602, "message": str(exc)}}
        stream_out.write(json.dumps(response, ensure_ascii=False) + "\n")
        stream_out.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--python", type=Path, required=True)
    args = parser.parse_args(argv)
    _serve(sys.stdin, sys.stdout, DemoExecutor(args.project, args.python))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
