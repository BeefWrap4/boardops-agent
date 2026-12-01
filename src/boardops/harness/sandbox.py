"""受限沙箱执行抽象层（SandboxExecutor）：内置 AST 白名单子进程沙箱，预留容器/MicroVM 替换接口。"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

_SAFE_SEGMENT_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_ALLOWED_IMPORTS = frozenset({"math", "statistics", "json", "re", "datetime", "collections", "itertools", "decimal"})
_FORBIDDEN_CALLS = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "__import__",
        "input",
        "globals",
        "locals",
        "vars",
        "getattr",
        "setattr",
        "delattr",
        "breakpoint",
        "memoryview",
    }
)


def _safe_seg(raw: str) -> str:
    return _SAFE_SEGMENT_RE.sub("_", raw.strip()).strip("._")[:48] or "default"


def resolve_jailed_workspace_root(
    base_dir: Path,
    *,
    tenant_id: str,
    user_id: str,
    session_id: str,
) -> Path:
    root = (base_dir / _safe_seg(tenant_id) / _safe_seg(user_id) / _safe_seg(session_id)).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def resolve_jailed_path(workspace_root: Path, rel_path: str) -> Path:
    """严格路径越狱防护（Path Jail）：拒绝绝对路径与 `../` 目录穿越。"""
    cleaned = rel_path.strip().lstrip("/\\")
    if not cleaned or cleaned.startswith("..") or ":" in cleaned:
        raise ValueError(f"非法相对文件路径：{rel_path}")
    target = (workspace_root / cleaned).resolve()
    root_resolved = workspace_root.resolve()
    if root_resolved != target and root_resolved not in target.parents:
        raise PermissionError(f"路径逃逸被拦截：{rel_path}")
    return target


def validate_python_ast(code: str) -> tuple[bool, str]:
    """静态 AST 白名单安全校验：禁止系统调用、文件 IO、网络模块与反射逃逸。"""
    if len(code) > 8_000:
        return False, "代码长度超出沙箱上限（8000 字符）"
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        return False, f"Python 语法错误：{exc}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in _ALLOWED_IMPORTS:
                    return False, f"沙箱禁止导入模块：{top}（仅放行：{sorted(_ALLOWED_IMPORTS)}）"
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if top not in _ALLOWED_IMPORTS:
                return False, f"沙箱禁止从模块导入：{top}"
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            return False, f"沙箱禁止访问双下划线魔术属性：{node.attr}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_CALLS:
            return False, f"沙箱禁止调用危险内建函数：{node.func.id}"
    return True, "ok"


class SandboxExecutor(ABC):
    """企业级沙箱执行抽象接口（可无缝替换为 Docker / gVisor / Firecracker MicroVM 后端）。"""

    backend_name: str = "abstract"

    @abstractmethod
    def run_python(self, code: str, *, timeout_sec: float = 5.0) -> dict[str, Any]:
        """在受限环境中执行纯计算/数据分析脚本并返回 stdout/result/error。"""


class SubprocessASTSandbox(SandboxExecutor):
    """轻量零外部依赖子进程 AST 白名单沙箱（带严格超时与输出截断）。"""

    backend_name = "subprocess_ast_whitelist"

    def run_python(self, code: str, *, timeout_sec: float = 5.0) -> dict[str, Any]:
        ok, reason = validate_python_ast(code)
        if not ok:
            return {"ok": False, "backend": self.backend_name, "error": reason, "stdout": ""}

        runner = (
            "import builtins, io, json, sys, contextlib\n"
            f"ALLOWED = {sorted(_ALLOWED_IMPORTS)!r}\n"
            "def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):\n"
            "    if name.split('.')[0] not in ALLOWED:\n"
            "        raise ImportError(f'Blocked import: {name}')\n"
            "    return __import__(name, globals, locals, fromlist, level)\n"
            "safe_builtins = {k: getattr(builtins, k) for k in ("
            "'abs','all','any','bool','dict','enumerate','float','int','len','list','max','min',"
            "'pow','print','range','reversed','round','set','sorted','str','sum','tuple','zip',"
            "'Exception','ValueError','TypeError','KeyError','ZeroDivisionError'"
            ")}\n"
            "safe_builtins['__import__'] = _safe_import\n"
            "buf = io.StringIO()\n"
            "ns = {'__builtins__': safe_builtins}\n"
            f"code = {code!r}\n"
            "try:\n"
            "    with contextlib.redirect_stdout(buf):\n"
            "        exec(compile(code, '<sandbox>', 'exec'), ns, ns)\n"
            "    out = {'ok': True, 'stdout': buf.getvalue()[:4000], 'result': repr(ns.get('result')) if 'result' in ns else None}\n"
            "except Exception as exc:\n"
            "    out = {'ok': False, 'stdout': buf.getvalue()[:2000], 'error': f'{type(exc).__name__}: {exc}'}\n"
            "sys.stdout.write(json.dumps(out, ensure_ascii=False))\n"
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", runner],
                capture_output=True,
                text=True,
                timeout=max(1.0, min(timeout_sec, 10.0)),
                check=False,
            )
            if proc.stdout.strip():
                parsed = json.loads(proc.stdout.strip())
                parsed["backend"] = self.backend_name
                return parsed
            return {
                "ok": False,
                "backend": self.backend_name,
                "stdout": "",
                "error": proc.stderr.strip()[:500] or f"Sandbox exited with code {proc.returncode}",
            }
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "backend": self.backend_name,
                "stdout": "",
                "error": f"沙箱计算超过 {timeout_sec}s 硬超时限制已终止",
            }
