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
import threading
import time
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from boardops.config import Settings, get_settings

logger = logging.getLogger(__name__)

_SAFE_SEGMENT_RE = re.compile(r"[^a-zA-Z0-9._-]+")
# 限制单 API 副本同时运行的 AST / Docker 沙箱并发数，防止资源耗尽
_AST_SANDBOX_SEMAPHORE = threading.BoundedSemaphore(2)
_DOCKER_SANDBOX_SEMAPHORE = threading.BoundedSemaphore(4)
_ALLOWED_IMPORTS = frozenset(
    {"math", "statistics", "json", "re", "datetime", "collections", "itertools", "decimal"}
)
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
        "modules",
        "builtins",
        "sys",
        "os",
        "posix",
        "nt",
        "subprocess",
        "importlib",
        "loader",
        "spec",
        "globals",
        "locals",
    }
)
_FORBIDDEN_SUBSCRIPT_KEYS = frozenset(
    {
        "__main__",
        "__builtins__",
        "builtins",
        "sys",
        "os",
        "posix",
        "nt",
        "subprocess",
        "socket",
        "ctypes",
        "importlib",
        "shutil",
        "pathlib",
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
    create: bool = True,
) -> Path:
    root = (base_dir / _safe_seg(tenant_id) / _safe_seg(user_id) / _safe_seg(session_id)).resolve()
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def resolve_jailed_path(workspace_root: Path, rel_path: str, *, allow_root: bool = False) -> Path:
    """严格路径越狱防护（Path Jail）：拒绝绝对路径、盘符路径、根目录自身与 `../` 目录穿越。"""
    raw = rel_path.strip()
    if not raw or raw.startswith(("/", "\\", "..")) or ":" in raw or "\x00" in raw:
        raise ValueError(f"非法相对文件路径：{rel_path}")
    target = (workspace_root / raw).resolve()
    root_resolved = workspace_root.resolve()
    if root_resolved == target:
        if allow_root:
            return target
        raise ValueError(f"禁止直接指向工作区根目录：{rel_path}")
    if root_resolved not in target.parents:
        raise PermissionError(f"路径逃逸被拦截：{rel_path}")
    return target


def _ast_max_depth(node: ast.AST, limit: int = 80) -> int:
    """迭代计算 AST 最大嵌套深度（严禁递归，防止深度嵌套表达式引发宿主机 RecursionError）。"""
    max_d = 0
    stack: list[tuple[ast.AST, int]] = [(node, 1)]
    while stack:
        cur, depth = stack.pop()
        if depth > max_d:
            max_d = depth
            if max_d > limit:
                return max_d
        for child in ast.iter_child_nodes(cur):
            stack.append((child, depth + 1))
    return max_d


def validate_python_ast(code: str) -> tuple[bool, str]:
    """静态 AST 白名单安全校验：禁止系统调用、文件 IO、网络模块、MatchClass、深嵌套 DoS 与反射逃逸。"""
    if len(code) > 8_000:
        return False, "代码长度超出沙箱上限（8000 字符）"
    try:
        tree = ast.parse(code, mode="exec")
    except (SyntaxError, RecursionError, MemoryError, ValueError) as exc:
        return False, f"Python 语法或复杂度校验失败：{exc}"
    if _ast_max_depth(tree, limit=80) > 80:
        return False, "代码 AST 嵌套深度超过沙箱安全上限（80 层）"

    _match_nodes: tuple[type[ast.AST], ...] = tuple(
        t
        for name in (
            "Match",
            "MatchClass",
            "MatchAs",
            "MatchMapping",
            "MatchSequence",
            "MatchStar",
            "MatchOr",
        )
        if (t := getattr(ast, name, None)) is not None
    )
    _type_param_nodes: tuple[type[ast.AST], ...] = tuple(
        t
        for name in ("TypeVar", "ParamSpec", "TypeVarTuple")
        if (t := getattr(ast, name, None)) is not None
    )

    for node in ast.walk(tree):
        if _match_nodes and isinstance(node, _match_nodes):
            return False, f"沙箱禁止使用模式匹配语法节点：{type(node).__name__}"
        if _type_param_nodes and isinstance(node, _type_param_nodes):
            tp_name = getattr(node, "name", "")
            if isinstance(tp_name, str) and tp_name.startswith("_"):
                return False, f"沙箱禁止下划线泛型参数名：{tp_name}"
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in _ALLOWED_IMPORTS:
                    return False, f"沙箱禁止导入模块：{top}（仅放行：{sorted(_ALLOWED_IMPORTS)}）"
                if alias.asname and alias.asname.startswith("_"):
                    return False, f"沙箱禁止使用下划线别名：{alias.asname}"
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if top not in _ALLOWED_IMPORTS:
                return False, f"沙箱禁止从模块导入：{top}"
            for alias in node.names:
                if alias.name.startswith("_") or (alias.asname and alias.asname.startswith("_")):
                    return False, f"沙箱禁止导入下划线内部符号：{alias.name}"
        elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            if node.name.startswith("_"):
                return False, f"沙箱禁止定义下划线内部函数或类：{node.name}"
        elif isinstance(node, ast.arg):
            if node.arg.startswith("_"):
                return False, f"沙箱禁止下划线参数名：{node.arg}"
        elif isinstance(node, ast.keyword):
            if node.arg and node.arg.startswith("_"):
                return False, f"沙箱禁止下划线关键字参数：{node.arg}"
        elif isinstance(node, ast.ExceptHandler):
            if node.name and node.name.startswith("_"):
                return False, f"沙箱禁止下划线异常变量：{node.name}"
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr in _FORBIDDEN_ATTRS:
                return False, f"沙箱禁止访问受限/内省属性：{node.attr}"
        elif isinstance(node, ast.Name) and node.id.startswith("_"):
            return False, f"沙箱禁止访问下划线内部标识符：{node.id}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_CALLS:
                return False, f"沙箱禁止调用危险内建函数：{node.func.id}"
            if isinstance(node.func, ast.Attribute) and node.func.attr in _FORBIDDEN_CALLS:
                return False, f"沙箱禁止调用受限函数属性：{node.func.attr}"
        elif isinstance(node, ast.Subscript):
            sl = node.slice
            if (
                isinstance(sl, ast.Constant)
                and isinstance(sl.value, str)
                and (
                    sl.value in _FORBIDDEN_SUBSCRIPT_KEYS
                    or (sl.value.startswith("__") and sl.value.endswith("__"))
                )
            ):
                return False, f"沙箱禁止下标索引敏感内部键：{sl.value}"
        elif isinstance(
            node,
            (
                ast.Global,
                ast.Nonlocal,
                ast.Delete,
                ast.Yield,
                ast.YieldFrom,
                ast.AsyncFunctionDef,
                ast.Await,
            ),
        ):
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
        if not _AST_SANDBOX_SEMAPHORE.acquire(timeout=min(10.0, max(1.0, timeout_sec))):
            return {
                "ok": False,
                "backend": self.backend_name,
                "error": "AST 沙箱并发槽位已满，请稍后重试。",
                "stdout": "",
            }
        try:
            return self._run_python_locked(code, timeout_sec=timeout_sec)
        finally:
            _AST_SANDBOX_SEMAPHORE.release()

    def _run_python_locked(self, code: str, *, timeout_sec: float = 5.0) -> dict[str, Any]:

        runner = (
            "def _boardops_sandbox_main():\n"
            "    import abc, builtins, contextlib, io, json, os, sys, types\n"
            "    _strptime_ns = None\n"
            "    try:\n"
            "        import _strptime as _sp_mod  # 预加载以支持受限环境下 datetime.strptime 正常运行\n"
            "        _strptime_ns = types.SimpleNamespace(_strptime_datetime=_sp_mod._strptime_datetime)\n"
            "    except Exception:\n"
            "        pass\n"
            f"    allowed_names = {sorted(_ALLOWED_IMPORTS)!r}\n"
            "    safe_mods = {}\n"
            "    for mod_name in allowed_names:\n"
            "        raw_mod = __import__(mod_name)\n"
            "        pub = {}\n"
            "        for attr_name in dir(raw_mod):\n"
            "            if attr_name.startswith('_'):\n"
            "                continue\n"
            "            if mod_name == 'collections' and attr_name == 'namedtuple':\n"
            "                continue\n"
            "            val = getattr(raw_mod, attr_name)\n"
            "            if isinstance(val, types.ModuleType) or isinstance(val, abc.ABCMeta):\n"
            "                continue\n"
            "            pub[attr_name] = val\n"
            "        safe_mods[mod_name] = types.SimpleNamespace(**pub)\n"
            "    res_fd = os.dup(1)\n"
            "    res_file = os.fdopen(res_fd, 'w', encoding='utf-8')\n"
            "    code_src = sys.stdin.read()\n"
            "    os.environ.clear()\n"
            "    try:\n"
            "        import resource\n"
            "        resource.setrlimit(resource.RLIMIT_CPU, (5, 5))\n"
            "        resource.setrlimit(resource.RLIMIT_AS, (160 * 1024 * 1024, 160 * 1024 * 1024))\n"
            "        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))\n"
            "        resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))\n"
            "    except Exception:\n"
            "        pass\n"
            "    compiled = compile(code_src, '<sandbox>', 'exec')\n"
            "    blocked_events = ('open', 'os.', 'posix.', 'nt.', 'subprocess.', 'socket.', 'ctypes.', 'sys._getframe', 'gc.', 'shutil.', 'winreg.', 'msvcrt.', 'webbrowser.', 'urllib.', 'http.', 'ftplib.', 'smtplib.', 'import', 'compile', 'code.__new__', 'exec')\n"
            "    exec_depth = [0]\n"
            "    def _irrevocable_guard(event, args):\n"
            "        if event == 'exec' and exec_depth[0] == 0:\n"
            "            exec_depth[0] = 1\n"
            "            return\n"
            "        if event == 'import' and args and args[0] == '_strptime':\n"
            "            return\n"
            "        for pref in blocked_events:\n"
            "            if event == pref or event.startswith(pref):\n"
            "                raise PermissionError(f'Sandbox audit blocked event: {event}')\n"
            "    def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):\n"
            "        if name == '_strptime' and _strptime_ns is not None:\n"
            "            return _strptime_ns\n"
            "        top = name.split('.')[0]\n"
            "        if top not in safe_mods:\n"
            "            raise ImportError(f'Blocked import: {name}')\n"
            "        return safe_mods[top]\n"
            "    class _BoundedIO(io.StringIO):\n"
            "        def __init__(self, cap=16384):\n"
            "            super().__init__()\n"
            "            self._cap = cap\n"
            "            self._written = 0\n"
            "        def write(self, s):\n"
            "            rem = self._cap - self._written\n"
            "            if rem <= 0:\n"
            "                return 0\n"
            "            chunk = s[:rem]\n"
            "            self._written += len(chunk)\n"
            "            return super().write(chunk)\n"
            "    safe_builtins = {k: getattr(builtins, k) for k in ("
            "'abs','all','any','bool','dict','enumerate','float','int','len','list','max','min',"
            "'pow','print','range','reversed','round','set','sorted','str','sum','tuple','zip',"
            "'Exception','ValueError','TypeError','KeyError','ZeroDivisionError'"
            ")}\n"
            "    safe_builtins['__import__'] = _safe_import\n"
            "    buf = _BoundedIO()\n"
            "    ns = {'__builtins__': safe_builtins}\n"
            "    g = globals()\n"
            "    for k in list(g.keys()):\n"
            "        if k != '__name__':\n"
            "            g.pop(k, None)\n"
            "    sys.addaudithook(_irrevocable_guard)\n"
            "    try:\n"
            "        with contextlib.redirect_stdout(buf):\n"
            "            exec(compiled, ns, ns)\n"
            "        raw_res = repr(ns.get('result'))[:4000] if 'result' in ns else None\n"
            "        out = {'ok': True, 'stdout': buf.getvalue()[:4000], 'result': raw_res}\n"
            "    except Exception as exc:\n"
            "        out = {'ok': False, 'stdout': buf.getvalue()[:2000], 'error': f'{type(exc).__name__}: {str(exc)[:500]}'}\n"
            "    res_file.write(json.dumps(out, ensure_ascii=False))\n"
            "    res_file.flush()\n"
            "    os._exit(0)\n"
            "_boardops_sandbox_main()\n"
        )
        # 严格剥离父进程全部环境变量，严禁泄露 GEMINI_API_KEY / JWT_SECRET / PG_DSN 等凭据
        minimal_env = {"PYTHONIOENCODING": "utf-8", "PATH": ""}
        if sys.platform == "win32" and "SYSTEMROOT" in __import__("os").environ:
            minimal_env["SYSTEMROOT"] = __import__("os").environ["SYSTEMROOT"]
        max_capture_bytes = 64 * 1024
        hard_timeout = max(1.0, min(timeout_sec, 10.0))
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-c", runner],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=minimal_env,
            )
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            try:
                proc.stdin.write(code.encode("utf-8"))
                proc.stdin.close()
            except BrokenPipeError:
                pass
            stdout_buf = bytearray()
            stderr_buf = bytearray()
            overflowed = {"flag": False}

            def _drain(stream, target: bytearray, cap: int) -> None:
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    if len(target) < cap:
                        target.extend(chunk[: cap - len(target)])
                    else:
                        overflowed["flag"] = True
                        try:
                            proc.kill()
                        except Exception as kill_exc:  # noqa: BLE001
                            logger.debug("AST sandbox kill skipped: %s", kill_exc)
                        break

            t_out = threading.Thread(
                target=_drain, args=(proc.stdout, stdout_buf, max_capture_bytes), daemon=True
            )
            t_err = threading.Thread(
                target=_drain, args=(proc.stderr, stderr_buf, 16 * 1024), daemon=True
            )
            t_out.start()
            t_err.start()
            try:
                proc.wait(timeout=hard_timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except Exception as wait_exc:  # noqa: BLE001
                    logger.debug("AST sandbox wait skipped: %s", wait_exc)
                return {
                    "ok": False,
                    "backend": self.backend_name,
                    "stdout": "",
                    "error": f"沙箱计算超过 {timeout_sec}s 硬超时限制已终止",
                }
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            if overflowed["flag"]:
                return {
                    "ok": False,
                    "backend": self.backend_name,
                    "stdout": stdout_buf.decode("utf-8", errors="replace")[:1000],
                    "error": "AST 沙箱输出超过 64 KiB 安全上限，已强制终止",
                }
            stdout_txt = stdout_buf.decode("utf-8", errors="replace").strip()
            stderr_txt = stderr_buf.decode("utf-8", errors="replace").strip()
            if stdout_txt:
                try:
                    parsed = json.loads(stdout_txt)
                except json.JSONDecodeError:
                    return {
                        "ok": False,
                        "backend": self.backend_name,
                        "stdout": stdout_txt[:1000],
                        "error": "沙箱输出非合法 JSON 载荷，已安全截断",
                    }
                if not isinstance(parsed, dict):
                    return {
                        "ok": False,
                        "backend": self.backend_name,
                        "stdout": stdout_txt[:1000],
                        "error": "沙箱返回非字典 JSON 载荷，已拒绝解析",
                    }
                return {
                    "ok": bool(parsed.get("ok", False)),
                    "backend": self.backend_name,
                    "stdout": str(parsed.get("stdout") or "")[:4000],
                    "result": (
                        str(parsed["result"])[:2048] if parsed.get("result") is not None else None
                    ),
                    **(
                        {"error": str(parsed["error"])[:1000]}
                        if parsed.get("error") is not None
                        else {}
                    ),
                }
            return {
                "ok": False,
                "backend": self.backend_name,
                "stdout": "",
                "error": stderr_txt[:500] or f"Sandbox exited with code {proc.returncode}",
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "backend": self.backend_name,
                "stdout": "",
                "error": f"沙箱执行异常：{exc}",
            }
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception as clean_exc:  # noqa: BLE001
                    logger.debug("AST sandbox cleanup skipped: %s", clean_exc)
            if proc is not None:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            for th in (locals().get("t_out"), locals().get("t_err")):
                if isinstance(th, threading.Thread) and th.is_alive():
                    th.join(timeout=1.0)


_CONTAINER_RUNNER_SCRIPT = (
    "import contextlib, io, json, os, sys\n"
    "res_fd = os.dup(1)\n"
    "res_file = os.fdopen(res_fd, 'w', encoding='utf-8')\n"
    "class _BoundedIO(io.StringIO):\n"
    "    def __init__(self, cap=16384):\n"
    "        super().__init__()\n"
    "        self._cap = cap\n"
    "        self._written = 0\n"
    "    def write(self, s):\n"
    "        rem = self._cap - self._written\n"
    "        if rem <= 0:\n"
    "            return 0\n"
    "        chunk = s[:rem]\n"
    "        self._written += len(chunk)\n"
    "        return super().write(chunk)\n"
    "code = sys.stdin.read()\n"
    "buf = _BoundedIO()\n"
    "ns = {}\n"
    "try:\n"
    "    with contextlib.redirect_stdout(buf):\n"
    "        exec(compile(code, '<docker-sandbox>', 'exec'), ns, ns)\n"
    "    res_val = None\n"
    "    if 'result' in ns:\n"
    "        raw_r = ns.get('result')\n"
    "        res_val = (raw_r[:2048] if isinstance(raw_r, str) else repr(raw_r)[:2048])\n"
    "    out = {'ok': True, 'stdout': buf.getvalue()[:4000], 'result': res_val}\n"
    "except Exception as exc:\n"
    "    out = {'ok': False, 'stdout': buf.getvalue()[:2000], 'error': f'{type(exc).__name__}: {exc}'[:1000]}\n"
    "res_file.write(json.dumps(out, ensure_ascii=False))\n"
    "res_file.flush()\n"
    "os._exit(0)\n"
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
        self._avail_lock = threading.Lock()
        self._avail_cache: tuple[float, bool] | None = None

    def is_available(self) -> bool:
        now = time.monotonic()
        with self._avail_lock:
            if self._avail_cache is not None and now - self._avail_cache[0] < 60.0:
                return self._avail_cache[1]
        if not shutil.which("docker"):
            with self._avail_lock:
                self._avail_cache = (now, False)
            return False
        try:
            proc = subprocess.run(
                ["docker", "image", "inspect", self.image],
                capture_output=True,
                text=True,
                timeout=6.0,
                check=False,
            )
            ok = proc.returncode == 0
        except Exception:  # noqa: BLE001
            ok = False
        with self._avail_lock:
            self._avail_cache = (now, ok)
        return ok

    def build_docker_command(
        self, container_name: str, *, workspace_dir: Path | None = None
    ) -> list[str]:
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
        allow_fallback: bool = True,
    ) -> dict[str, Any]:
        eff_fallback = bool(self.fallback_to_ast and allow_fallback)
        if len(code) > 12_000:
            return {
                "ok": False,
                "backend": self.backend_name,
                "error": "代码长度超出容器沙箱上限（12000 字符）",
                "stdout": "",
            }
        if not self.is_available():
            if eff_fallback:
                res = self._ast_fallback.run_python(
                    code, timeout_sec=timeout_sec, workspace_dir=workspace_dir
                )
                res["fallback_from"] = self.backend_name
                return res
            return {
                "ok": False,
                "backend": self.backend_name,
                "stdout": "",
                "error": "Docker 容器沙箱引擎不可用（请检查 Docker Daemon 或切换 SANDBOX_BACKEND=ast）",
            }

        if not _DOCKER_SANDBOX_SEMAPHORE.acquire(timeout=10.0):
            return {
                "ok": False,
                "backend": self.backend_name,
                "stdout": "",
                "error": "容器沙箱并发槽位已满，请稍后重试",
            }
        container_name = f"bops-sbx-{uuid.uuid4().hex[:10]}"
        cmd = self.build_docker_command(container_name, workspace_dir=workspace_dir)
        hard_timeout = max(2.0, min(timeout_sec + 3.0, 20.0))
        max_capture_bytes = 64 * 1024
        proc: subprocess.Popen[bytes] | None = None
        exited_normally = False
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            try:
                proc.stdin.write(code.encode("utf-8"))
                proc.stdin.close()
            except BrokenPipeError:
                pass

            stdout_buf = bytearray()
            stderr_buf = bytearray()
            overflowed = {"flag": False}

            def _drain(stream, target: bytearray, cap: int) -> None:
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    if len(target) < cap:
                        target.extend(chunk[: cap - len(target)])
                    else:
                        overflowed["flag"] = True
                        try:
                            proc.kill()
                        except Exception as kill_exc:  # noqa: BLE001
                            logger.debug("Docker sandbox kill skipped: %s", kill_exc)
                        break

            t_out = threading.Thread(
                target=_drain, args=(proc.stdout, stdout_buf, max_capture_bytes), daemon=True
            )
            t_err = threading.Thread(
                target=_drain, args=(proc.stderr, stderr_buf, 16 * 1024), daemon=True
            )
            t_out.start()
            t_err.start()
            try:
                proc.wait(timeout=hard_timeout)
                exited_normally = not overflowed["flag"]
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except Exception as wait_exc:  # noqa: BLE001
                    logger.debug("Docker sandbox wait skipped: %s", wait_exc)
                try:
                    subprocess.run(
                        ["docker", "rm", "-f", container_name],
                        capture_output=True,
                        timeout=4.0,
                        check=False,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "Cleanup timed-out sandbox container %s failed: %s", container_name, exc
                    )
                if overflowed["flag"]:
                    return {
                        "ok": False,
                        "backend": self.backend_name,
                        "stdout": stdout_buf.decode("utf-8", errors="replace")[:1000],
                        "error": "容器沙箱输出超过 64 KiB 安全上限，已终止并回收容器",
                    }
                return {
                    "ok": False,
                    "backend": self.backend_name,
                    "stdout": "",
                    "error": f"容器沙箱执行超过 {timeout_sec}s 硬超时限制已强制销毁",
                }
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            if overflowed["flag"]:
                subprocess.run(
                    ["docker", "rm", "-f", container_name],
                    capture_output=True,
                    timeout=4.0,
                    check=False,
                )
                return {
                    "ok": False,
                    "backend": self.backend_name,
                    "stdout": stdout_buf.decode("utf-8", errors="replace")[:1000],
                    "error": "容器沙箱输出超过 64 KiB 安全上限，已终止并回收容器",
                }
            stdout_txt = stdout_buf.decode("utf-8", errors="replace").strip()
            stderr_txt = stderr_buf.decode("utf-8", errors="replace").strip()
            if stdout_txt:
                last_line = stdout_txt.splitlines()[-1]
                try:
                    parsed = json.loads(last_line)
                except json.JSONDecodeError:
                    return {
                        "ok": False,
                        "backend": self.backend_name,
                        "stdout": stdout_txt[:1000],
                        "error": "容器沙箱输出非合法 JSON 载荷，已安全截断",
                    }
                if not isinstance(parsed, dict):
                    return {
                        "ok": False,
                        "backend": self.backend_name,
                        "stdout": stdout_txt[:1000],
                        "error": "容器沙箱输出非字典 JSON 载荷，已安全截断",
                    }
                safe_out: dict[str, Any] = {
                    "ok": bool(parsed.get("ok", False)),
                    "backend": self.backend_name,
                    "stdout": str(parsed.get("stdout") or "")[:4000],
                    "result": (
                        str(parsed["result"])[:2048] if parsed.get("result") is not None else None
                    ),
                    "isolation": {
                        "network": "none",
                        "read_only_rootfs": True,
                        "memory": self.memory,
                        "cpus": self.cpus,
                        "pids_limit": self.pids_limit,
                        "non_root": True,
                    },
                }
                if parsed.get("error") is not None:
                    safe_out["error"] = str(parsed["error"])[:1000]
                return safe_out
            err_msg = stderr_txt[:500] or f"Container exited with code {proc.returncode}"
            if (
                "Unable to find image" in err_msg
                or "Cannot connect to the Docker daemon" in err_msg
            ):
                with self._avail_lock:
                    self._avail_cache = None
                if eff_fallback:
                    logger.warning(
                        "Docker sandbox image/daemon unavailable (%s); falling back to AST sandbox.",
                        err_msg,
                    )
                    res = self._ast_fallback.run_python(
                        code, timeout_sec=timeout_sec, workspace_dir=workspace_dir
                    )
                    res["fallback_from"] = self.backend_name
                    return res
            return {"ok": False, "backend": self.backend_name, "stdout": "", "error": err_msg}
        except OSError as exc:
            return {
                "ok": False,
                "backend": self.backend_name,
                "stdout": "",
                "error": f"容器沙箱启动异常：{exc}",
            }
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception as clean_exc:  # noqa: BLE001
                    logger.debug("Docker sandbox reap skipped: %s", clean_exc)
            if proc is not None:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            for th in (locals().get("t_out"), locals().get("t_err")):
                if isinstance(th, threading.Thread) and th.is_alive():
                    th.join(timeout=1.0)
            if not exited_normally:
                try:
                    subprocess.run(
                        ["docker", "rm", "-f", container_name],
                        capture_output=True,
                        timeout=4.0,
                        check=False,
                    )
                except Exception as rm_exc:  # noqa: BLE001
                    logger.debug("Docker sandbox final rm skipped: %s", rm_exc)
            _DOCKER_SANDBOX_SEMAPHORE.release()


def create_sandbox_executor(settings: Settings | None = None) -> SandboxExecutor:
    """按配置创建沙箱执行器：生产环境默认 Fail-Closed 不静默降级至宿主机 AST，开发或显式配置方允许降级。"""
    cfg = settings or get_settings()
    if cfg.sandbox_backend == "ast" or cfg.demo_mode:
        return SubprocessASTSandbox()
    allow_fallback = bool(
        cfg.sandbox_fallback_to_ast or (cfg.sandbox_backend == "auto" and cfg.allow_dev_defaults)
    )
    return DockerSandboxExecutor(
        image=cfg.sandbox_docker_image,
        memory=cfg.sandbox_docker_memory,
        cpus=cfg.sandbox_docker_cpus,
        pids_limit=cfg.sandbox_docker_pids_limit,
        fallback_to_ast=allow_fallback,
    )
