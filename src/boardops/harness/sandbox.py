"""受限沙箱执行抽象层（SandboxExecutor）：支持真隔离短生命周期 Docker 容器与轻量 AST 白名单双后端。"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import re
import shutil
import subprocess
import sys
import time
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from boardops.config import Settings, get_settings

logger = logging.getLogger(__name__)

_SAFE_SEGMENT_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_ALLOWED_IMPORTS = frozenset({"math", "statistics", "json", "re", "datetime", "collections", "itertools", "decimal"})
_FORBIDDEN_ATTRS = frozenset(
    {
        "gi_frame",
        "gi_code",
        "gi_yieldfrom",
        "gi_running",
        "cr_frame",
        "cr_code",
        "cr_await",
        "cr_origin",
        "ag_frame",
        "ag_code",
        "ag_await",
        "f_back",
        "f_globals",
        "f_locals",
        "f_builtins",
        "f_code",
        "f_trace",
        "tb_frame",
        "tb_next",
        "co_consts",
        "co_code",
        "co_names",
        "func_globals",
        "func_code",
        "im_func",
        "im_self",
        "format",
        "format_map",
        "mro",
        "subclasses",
    }
)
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
        "hasattr",
        "breakpoint",
        "memoryview",
        "type",
        "object",
        "super",
        "dir",
    }
)


def _safe_seg(raw: str) -> str:
    """防工作区目录碰撞的安全段名：清洗字符并附加原串哈希后缀，避免 alice@x 与 alice_x 撞车。"""
    norm = raw.strip() or "default"
    clean = _SAFE_SEGMENT_RE.sub("_", norm).strip("._")[:32] or "seg"
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:10]
    return f"{clean}_{digest}"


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
    """严格路径越狱防护（Path Jail）：拒绝绝对路径、盘符路径与 `../` 目录穿越。"""
    raw = rel_path.strip()
    if not raw or raw.startswith(("/", "\\", "..")) or ":" in raw or "\x00" in raw:
        raise ValueError(f"非法相对文件路径：{rel_path}")
    target = (workspace_root / raw).resolve()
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
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr in _FORBIDDEN_ATTRS:
                return False, f"沙箱禁止访问受限/内省属性：{node.attr}"
        elif isinstance(node, ast.Name) and node.id.startswith("_"):
            return False, f"沙箱禁止访问下划线内部标识符：{node.id}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_CALLS:
            return False, f"沙箱禁止调用危险内建函数：{node.func.id}"
        elif isinstance(node, (ast.Global, ast.Nonlocal, ast.Delete, ast.Yield, ast.YieldFrom, ast.AsyncFunctionDef, ast.Await)):
            return False, f"沙箱禁止使用受限语法节点：{type(node).__name__}"
    return True, "ok"


class SandboxExecutor(ABC):
    """企业级沙箱执行抽象接口（支持零侵入切换 AST 子进程 / Docker 短生命周期容器 / MicroVM）。"""

    backend_name: str = "abstract"

    @abstractmethod
    def run_python(
        self,
        code: str,
        *,
        timeout_sec: float = 5.0,
        workspace_dir: Path | None = None,
    ) -> dict[str, Any]:
        """在受限环境中执行纯计算/数据分析脚本并返回 stdout/result/error。"""


class SubprocessASTSandbox(SandboxExecutor):
    """轻量零外部依赖子进程 AST 白名单沙箱（带严格超时与输出截断，适合无 Docker 的 Serverless 环境）。"""

    backend_name = "subprocess_ast_whitelist"

    def run_python(
        self,
        code: str,
        *,
        timeout_sec: float = 5.0,
        workspace_dir: Path | None = None,
    ) -> dict[str, Any]:
        _ = workspace_dir
        ok, reason = validate_python_ast(code)
        if not ok:
            return {"ok": False, "backend": self.backend_name, "error": reason, "stdout": ""}

        runner = (
            "import builtins, contextlib, io, json, os, sys\n"
            f"ALLOWED = {sorted(_ALLOWED_IMPORTS)!r}\n"
            "for _m in ALLOWED:\n"
            "    __import__(_m)\n"
            "os.environ.clear()\n"
            "try:\n"
            "    import resource\n"
            "    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))\n"
            "    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))\n"
            "    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))\n"
            "    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))\n"
            "except Exception:\n"
            "    pass\n"
            "_code_src = sys.stdin.read()\n"
            "_BLOCKED_MODS = frozenset({'os','posix','nt','subprocess','socket','ssl','http','urllib','ctypes','shutil','pathlib','glob','tempfile','multiprocessing','pty','fcntl','signal','gc','inspect','importlib','webbrowser','winreg','msvcrt'})\n"
            "_BLOCKED_EVENTS = ('open', 'os.', 'posix.', 'nt.', 'subprocess.', 'socket.', 'ctypes.', 'sys._getframe', 'gc.', 'shutil.', 'winreg.', 'msvcrt.', 'webbrowser.', 'urllib.', 'http.', 'ftplib.', 'smtplib.')\n"
            "_guard_active = False\n"
            "def _audit_guard(event, args):\n"
            "    if not _guard_active:\n"
            "        return\n"
            "    if event == 'import':\n"
            "        mod = str(args[0] if args else '').split('.')[0]\n"
            "        if mod in _BLOCKED_MODS:\n"
            "            raise PermissionError(f'Sandbox audit blocked import: {mod}')\n"
            "        return\n"
            "    for pref in _BLOCKED_EVENTS:\n"
            "        if event == pref or event.startswith(pref):\n"
            "            raise PermissionError(f'Sandbox audit blocked event: {event}')\n"
            "sys.addaudithook(_audit_guard)\n"
            "_real_import = builtins.__import__\n"
            "def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):\n"
            "    if name.split('.')[0] not in ALLOWED:\n"
            "        raise ImportError(f'Blocked import: {name}')\n"
            "    return _real_import(name, globals, locals, fromlist, level)\n"
            "safe_builtins = {k: getattr(builtins, k) for k in ("
            "'abs','all','any','bool','dict','enumerate','float','int','len','list','max','min',"
            "'pow','print','range','reversed','round','set','sorted','str','sum','tuple','zip',"
            "'Exception','ValueError','TypeError','KeyError','ZeroDivisionError'"
            ")}\n"
            "safe_builtins['__import__'] = _safe_import\n"
            "buf = io.StringIO()\n"
            "ns = {'__builtins__': safe_builtins}\n"
            "compiled = compile(_code_src, '<sandbox>', 'exec')\n"
            "try:\n"
            "    _guard_active = True\n"
            "    with contextlib.redirect_stdout(buf):\n"
            "        exec(compiled, ns, ns)\n"
            "    _guard_active = False\n"
            "    out = {'ok': True, 'stdout': buf.getvalue()[:4000], 'result': repr(ns.get('result')) if 'result' in ns else None}\n"
            "except Exception as exc:\n"
            "    _guard_active = False\n"
            "    out = {'ok': False, 'stdout': buf.getvalue()[:2000], 'error': f'{type(exc).__name__}: {exc}'}\n"
            "sys.stdout.write(json.dumps(out, ensure_ascii=False))\n"
        )
        # 严格剥离父进程全部环境变量，严禁泄露 GEMINI_API_KEY / JWT_SECRET / PG_DSN 等凭据
        minimal_env = {"PYTHONIOENCODING": "utf-8", "PATH": ""}
        if sys.platform == "win32" and "SYSTEMROOT" in __import__("os").environ:
            minimal_env["SYSTEMROOT"] = __import__("os").environ["SYSTEMROOT"]
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", runner],
                input=code,
                env=minimal_env,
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


_CONTAINER_RUNNER_SCRIPT = (
    "import contextlib, io, json, sys\n"
    "code = sys.stdin.read()\n"
    "buf = io.StringIO()\n"
    "ns = {}\n"
    "try:\n"
    "    with contextlib.redirect_stdout(buf):\n"
    "        exec(compile(code, '<docker-sandbox>', 'exec'), ns, ns)\n"
    "    out = {'ok': True, 'stdout': buf.getvalue()[:4000], 'result': repr(ns.get('result')) if 'result' in ns else None}\n"
    "except Exception as exc:\n"
    "    out = {'ok': False, 'stdout': buf.getvalue()[:2000], 'error': f'{type(exc).__name__}: {exc}'}\n"
    "sys.stdout.write(json.dumps(out, ensure_ascii=False))\n"
)


class DockerSandboxExecutor(SandboxExecutor):
    """生产级短生命周期 Docker 容器隔离沙箱（断网 + 只读根文件系统 + 非特权用户 + 内存/CPU/PID 硬限额）。"""

    backend_name = "docker_ephemeral_container"

    def __init__(
        self,
        *,
        image: str = "python:3.12-slim",
        memory: str = "256m",
        cpus: str = "0.5",
        pids_limit: int = 64,
        fallback_to_ast: bool = True,
    ) -> None:
        self.image = image
        self.memory = memory
        self.cpus = cpus
        self.pids_limit = max(16, int(pids_limit))
        self.fallback_to_ast = fallback_to_ast
        self._ast_fallback = SubprocessASTSandbox()
        self._avail_cache: tuple[float, bool] | None = None

    def is_available(self) -> bool:
        now = time.monotonic()
        if self._avail_cache is not None and now - self._avail_cache[0] < 60.0:
            return self._avail_cache[1]
        if not shutil.which("docker"):
            self._avail_cache = (now, False)
            return False
        try:
            proc = subprocess.run(
                ["docker", "image", "inspect", self.image],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            ok = proc.returncode == 0
        except Exception:  # noqa: BLE001
            ok = False
        self._avail_cache = (now, ok)
        return ok

    def build_docker_command(self, container_name: str, *, workspace_dir: Path | None = None) -> list[str]:
        """构造零信任容器隔离参数（可供单测直接断言安全旗标完整性）。"""
        cmd = [
            "docker",
            "run",
            "--rm",
            "-i",
            "--name",
            container_name,
            "--network=none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",
            "--memory",
            self.memory,
            "--memory-swap",
            self.memory,
            "--cpus",
            self.cpus,
            "--pids-limit",
            str(self.pids_limit),
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user",
            "65534:65534",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            "HOME=/tmp",
        ]
        if workspace_dir is not None and workspace_dir.exists():
            cmd.extend(["-v", f"{workspace_dir.resolve()}:/workspace:ro", "-w", "/workspace"])
        cmd.extend([self.image, "python3", "-I", "-c", _CONTAINER_RUNNER_SCRIPT])
        return cmd

    def run_python(
        self,
        code: str,
        *,
        timeout_sec: float = 5.0,
        workspace_dir: Path | None = None,
    ) -> dict[str, Any]:
        if len(code) > 12_000:
            return {"ok": False, "backend": self.backend_name, "error": "代码长度超出容器沙箱上限（12000 字符）", "stdout": ""}
        if not self.is_available():
            if self.fallback_to_ast:
                res = self._ast_fallback.run_python(code, timeout_sec=timeout_sec, workspace_dir=workspace_dir)
                res["fallback_from"] = self.backend_name
                return res
            return {
                "ok": False,
                "backend": self.backend_name,
                "stdout": "",
                "error": "Docker 容器沙箱引擎不可用（请检查 Docker Daemon 或切换 SANDBOX_BACKEND=ast）",
            }

        container_name = f"bops-sbx-{uuid.uuid4().hex[:10]}"
        cmd = self.build_docker_command(container_name, workspace_dir=workspace_dir)
        hard_timeout = max(2.0, min(timeout_sec + 3.0, 20.0))
        try:
            proc = subprocess.run(
                cmd,
                input=code,
                capture_output=True,
                text=True,
                timeout=hard_timeout,
                check=False,
            )
            if proc.stdout.strip():
                last_line = proc.stdout.strip().splitlines()[-1]
                parsed = json.loads(last_line)
                parsed["backend"] = self.backend_name
                parsed["isolation"] = {
                    "network": "none",
                    "read_only_rootfs": True,
                    "memory": self.memory,
                    "cpus": self.cpus,
                    "pids_limit": self.pids_limit,
                    "non_root": True,
                }
                return parsed
            err_msg = proc.stderr.strip()[:500] or f"Container exited with code {proc.returncode}"
            if self.fallback_to_ast and ("Unable to find image" in err_msg or "Cannot connect to the Docker daemon" in err_msg):
                logger.warning("Docker sandbox image/daemon unavailable (%s); falling back to AST sandbox.", err_msg)
                res = self._ast_fallback.run_python(code, timeout_sec=timeout_sec, workspace_dir=workspace_dir)
                res["fallback_from"] = self.backend_name
                return res
            return {"ok": False, "backend": self.backend_name, "stdout": "", "error": err_msg}
        except subprocess.TimeoutExpired:
            try:
                subprocess.run(["docker", "rm", "-f", container_name], capture_output=True, timeout=4.0, check=False)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Cleanup timed-out sandbox container %s failed: %s", container_name, exc)
            return {
                "ok": False,
                "backend": self.backend_name,
                "stdout": "",
                "error": f"容器沙箱执行超过 {timeout_sec}s 硬超时限制已强制销毁",
            }


def create_sandbox_executor(settings: Settings | None = None) -> SandboxExecutor:
    """按配置创建沙箱执行器：Cloud Run / Serverless 自动选 AST，本地/企业容器环境按需启用 Docker 真隔离。"""
    cfg = settings or get_settings()
    if cfg.sandbox_backend == "ast" or cfg.demo_mode:
        return SubprocessASTSandbox()
    docker_sbx = DockerSandboxExecutor(
        image=cfg.sandbox_docker_image,
        memory=cfg.sandbox_docker_memory,
        cpus=cfg.sandbox_docker_cpus,
        pids_limit=cfg.sandbox_docker_pids_limit,
        fallback_to_ast=(cfg.sandbox_backend == "auto"),
    )
    if cfg.sandbox_backend == "docker":
        return docker_sbx
    return docker_sbx if docker_sbx.is_available() else SubprocessASTSandbox()
