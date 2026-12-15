"""M2.2 研发底软辅助插件核心引擎（boardops-rd-assist）：C 源码符号定位、Git 回归归因、Bring-up 寄存器审校与调试 Patch 生成。

安全红线：
1. 严格路径沙箱（所有文件路径经 resolve().is_relative_to(repo_root) 校验，阻断 ../ 穿越与符号链接越狱）；
2. 零 Shell 注入（全部 git 只读命令以 subprocess.run(argv, shell=False) 执行，严禁参数以 '-' 开头防止选项注入）；
3. 调试命令 Patch 生成仅产出标准 Unified Diff 草稿，绝不直接改写源码主干，经 HITL 审批后写入个人隔离工作区。
"""

from __future__ import annotations

import difflib
import re
import subprocess
import time
from pathlib import Path
from typing import Any

_C_EXTENSIONS = frozenset({".c", ".h", ".cc", ".cpp", ".hpp"})
_FUNC_SIG_RE = re.compile(
    r"^(?:static\s+|inline\s+|extern\s+)*(?:const\s+)?[A-Za-z_][A-Za-z0-9_\s\*]+?\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*\{?"
)
_REG_ENTRY_RE = re.compile(
    r"\{\s*(0x[0-9A-Fa-f]{2,4})\s*,\s*(0x[0-9A-Fa-f]{1,4}|\d+)\s*(?:,\s*\"([^\"]+)\")?\s*\}"
)
_DEBUG_CMD_REG_RE = re.compile(
    r'REGISTER_DEBUG_CMD\(\s*"([^"]+)"\s*,\s*"([^"]*)"\s*,\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)'
)
_ALARM_MACRO_RE = re.compile(r"\bALM_[A-Z0-9_]+\b")
_SAFE_CMD_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,48}$")

# 确定性芯片寄存器初始化硬规则（Bring-up 审校核心规则库，零概率漂移）
_READ_ONLY_REGISTERS: dict[int, dict[str, str]] = {
    0x182: {
        "chip": "LMK04828",
        "field": "RB_PLL1_LD_LOST / RB_PLL1_LD",
        "citation": "ti_lmk04828_datasheet.pdf P.89",
        "reason": "0x182 为只读锁相环状态回读寄存器，Bring-up 初始化表严禁对其执行写操作。",
    },
    0x183: {
        "chip": "LMK04828",
        "field": "RB_PLL2_LD_LOST / RB_PLL2_LD",
        "citation": "ti_lmk04828_datasheet.pdf P.90",
        "reason": "0x183 为只读 PLL2 状态回读寄存器，初始化表不应写入。",
    },
    0x184: {
        "chip": "LMK04828",
        "field": "RB_DAC_VALUE / RB_HOLDOVER",
        "citation": "ti_lmk04828_datasheet.pdf P.91",
        "reason": "0x184 为 Holdover DAC 状态回读寄存器，严禁与 0x182 混淆写入。",
    },
}


def resolve_safe_repo_root(repo_root: str | Path) -> Path:
    root = Path(repo_root).resolve()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"代码仓目录不存在: {root}")
    return root


def _is_safe_repo_file(root: Path, candidate: Path) -> bool:
    """确认候选文件自身与路径链均非符号链接且解析后仍严格落在授权代码仓内。"""
    try:
        if candidate.is_symlink():
            return False
        cur = root
        rel_parts = candidate.relative_to(root).parts
        for part in rel_parts:
            cur = cur / part
            if cur.is_symlink():
                return False
        resolved = candidate.resolve()
        return resolved.is_relative_to(root) and resolved.is_file()
    except (OSError, ValueError):
        return False


def _resolve_safe_subpath(repo_root: Path, rel_path: str) -> Path:
    if not rel_path or "\x00" in rel_path:
        raise ValueError("文件路径非法")
    p_rel = Path(rel_path)
    if p_rel.is_absolute():
        raise PermissionError(f"路径越界拦截：'{rel_path}' 不允许使用绝对路径")
    cur = repo_root
    for part in p_rel.parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            raise PermissionError(f"符号链接越狱拦截：'{rel_path}' 包含符号链接组件")
    candidate = (repo_root / rel_path).resolve()
    if not candidate.is_relative_to(repo_root):
        raise PermissionError(f"路径越界拦截：'{rel_path}' 超出授权代码仓边界")
    return candidate


def _find_enclosing_c_function(lines: list[str], target_idx: int) -> str:
    for i in range(target_idx, max(-1, target_idx - 80), -1):
        line = lines[i].strip()
        if not line or line.startswith(("//", "/*", "*", "#", "if ", "for ", "while ", "switch ")):
            continue
        m = _FUNC_SIG_RE.match(line)
        if m:
            return m.group(1)
    return "<global>"


def locate_c_code_by_log_or_symbol(
    query: str,
    *,
    repo_root: str | Path,
    max_matches: int = 12,
    context_lines: int = 4,
) -> dict[str, Any]:
    """根据日志关键字、告警宏或函数/寄存器符号在授权 C 代码仓中精准定位文件、行号与所属函数。"""
    clean_q = (query or "").strip()
    if len(clean_q) < 2:
        raise ValueError("检索符号长度至少 2 个字符")
    root = resolve_safe_repo_root(repo_root)
    q_low = clean_q.lower()

    matches: list[dict[str, Any]] = []
    files_scanned = 0
    source_files = sorted(
        (
            p
            for p in root.rglob("*")
            if p.suffix.lower() in _C_EXTENSIONS
            and ".git" not in p.parts
            and _is_safe_repo_file(root, p)
        ),
        key=lambda p: (
            0 if p.suffix.lower() in {".c", ".cc", ".cpp"} else 1,
            p.relative_to(root).as_posix(),
        ),
    )
    for fpath in source_files:
        files_scanned += 1
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        rel = fpath.relative_to(root).as_posix()
        for idx, line in enumerate(lines):
            if q_low in line.lower():
                start = max(0, idx - context_lines)
                end = min(len(lines), idx + context_lines + 1)
                snippet = "\n".join(
                    f"{ln_no}: {lines[ln_no - 1]}" for ln_no in range(start + 1, end + 1)
                )
                matches.append(
                    {
                        "file": rel,
                        "line": idx + 1,
                        "location": f"{rel}:{idx + 1}",
                        "function": _find_enclosing_c_function(lines, idx),
                        "matched_line": line.strip(),
                        "snippet": snippet,
                    }
                )
                if len(matches) >= max_matches:
                    break
        if len(matches) >= max_matches:
            break

    return {
        "query": clean_q,
        "repo_root": str(root.as_posix()),
        "files_scanned": files_scanned,
        "match_count": len(matches),
        "matches": matches,
    }


def trace_git_regression(
    symbol_or_path: str,
    *,
    repo_root: str | Path,
    max_commits: int = 5,
) -> dict[str, Any]:
    """只读追溯引入特定符号、宏或文件变更的 Git Commit（零 shell 注入、严禁参数选项注入）。"""
    token = (symbol_or_path or "").strip()
    if not token or token.startswith("-") or "\x00" in token or "\n" in token or "\r" in token:
        raise ValueError(f"非法 Git 追溯参数（禁止以 '-' 开头或含控制字符）: {token!r}")
    root = resolve_safe_repo_root(repo_root)
    if not (root / ".git").exists():
        raise ValueError(f"目录未初始化为 Git 仓库: {root}")

    limit = max(1, min(10, int(max_commits)))
    # 判断是仓库内相对路径还是代码符号（非法路径语法或非文件符号自动降级为 -G 符号追溯，避免合法查询误抛越界）
    is_file = False
    rel_posix = ""
    try:
        cand = _resolve_safe_subpath(root, token)
        if cand.exists() and cand.is_file():
            is_file = True
            rel_posix = cand.relative_to(root).as_posix()
    except (PermissionError, ValueError):
        is_file = False

    fmt = "%H%x1f%ad%x1f%an%x1f%s"
    if is_file:
        cmd = ["git", "log", f"-n{limit}", "--date=short", f"--format={fmt}", "--", rel_posix]
        mode = "file_history"
    else:
        cmd = [
            "git",
            "log",
            f"-n{limit}",
            "--date=short",
            f"--format={fmt}",
            "-G",
            re.escape(token),
        ]
        mode = "symbol_diff_grep"

    deadline = time.monotonic() + 14.0
    proc = subprocess.run(
        cmd, cwd=str(root), capture_output=True, text=True, check=False, timeout=8
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git log 执行失败: {proc.stderr.strip()[:300]}")

    commits: list[dict[str, Any]] = []
    for raw_line in proc.stdout.splitlines():
        parts = raw_line.split("\x1f")
        if len(parts) != 4:
            continue
        commit_hash, cdate, author, subject = parts
        remaining = deadline - time.monotonic()
        diff_excerpt = ""
        if remaining >= 0.5:
            show_cmd = ["git", "show", "--stat", "--patch", "-U2", commit_hash]
            if is_file:
                show_cmd.extend(["--", rel_posix])
            try:
                show_proc = subprocess.run(
                    show_cmd,
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=min(4.0, remaining),
                )
                diff_excerpt = show_proc.stdout[:1800].strip() if show_proc.returncode == 0 else ""
            except subprocess.TimeoutExpired:
                diff_excerpt = "(diff truncated due to timeout budget)"
        commits.append(
            {
                "commit": commit_hash[:10],
                "full_hash": commit_hash,
                "date": cdate,
                "author": author,
                "subject": subject,
                "diff_excerpt": diff_excerpt,
            }
        )

    return {
        "query": token,
        "mode": mode,
        "commit_count": len(commits),
        "commits": commits,
    }


def audit_register_init_table(
    rel_file_path: str,
    *,
    repo_root: str | Path,
    extra_readonly_registers: dict[int, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """审校 C 驱动芯片寄存器初始化表：检查只读寄存器误写（含项目自定义 SVD/YAML 字典）、SPI 提前加锁顺序冲突与重复覆写隐患。"""
    root = resolve_safe_repo_root(repo_root)
    fpath = _resolve_safe_subpath(root, rel_file_path)
    if not fpath.exists() or not fpath.is_file():
        raise FileNotFoundError(f"初始化源文件不存在: {rel_file_path}")

    readonly_map: dict[int, dict[str, str]] = {
        **_READ_ONLY_REGISTERS,
        **(extra_readonly_registers or {}),
    }
    lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
    entries: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []

    spi_locked_at_line: int | None = None
    seen_writes: dict[int, tuple[int, int]] = {}

    for line_no, line in enumerate(lines, start=1):
        m = _REG_ENTRY_RE.search(line)
        if not m:
            continue
        addr_str, val_str, label = m.group(1), m.group(2), (m.group(3) or "")
        addr = int(addr_str, 16)
        val = int(val_str, 16) if val_str.lower().startswith("0x") else int(val_str)
        entries.append(
            {"line": line_no, "addr": f"0x{addr:03X}", "value": f"0x{val:02X}", "label": label}
        )

        # 规则 1：严禁在初始化表中写入只读状态回读寄存器（合并项目自定义 SVD/YAML 与内置规则）
        if addr in readonly_map:
            meta = readonly_map[addr]
            findings.append(
                {
                    "severity": "HIGH",
                    "rule_id": "RO_REGISTER_WRITE",
                    "line": line_no,
                    "addr": f"0x{addr:03X}",
                    "value": f"0x{val:02X}",
                    "chip": meta["chip"],
                    "citation": meta["citation"],
                    "message": meta["reason"],
                }
            )

        # 规则 2：LMK04828 0x143 高位锁死（0xFF 或含 LOCK 标签）后，后续全部 SPI 寄存器写入将静默失败
        if spi_locked_at_line is not None and addr != 0x143:
            findings.append(
                {
                    "severity": "CRITICAL",
                    "rule_id": "WRITE_AFTER_SPI_LOCK",
                    "line": line_no,
                    "addr": f"0x{addr:03X}",
                    "value": f"0x{val:02X}",
                    "chip": "LMK04828",
                    "citation": "ti_lmk04828_datasheet.pdf P.64 (0x143)",
                    "message": (
                        f"第 {spi_locked_at_line} 行已对 0x143 提前置位 SPI 写保护锁，"
                        f"导致第 {line_no} 行写入 0x{addr:03X} ({label}) 会被硬件丢弃，需将加锁移至初始化末尾。"
                    ),
                }
            )
        if addr == 0x143 and (val == 0xFF or "LOCK" in label.upper()):
            spi_locked_at_line = line_no

        # 规则 3：同地址非软复位重复覆写告警
        if addr in seen_writes and addr != 0x000:
            prev_line, prev_val = seen_writes[addr]
            if prev_val != val:
                findings.append(
                    {
                        "severity": "MEDIUM",
                        "rule_id": "DUPLICATE_REG_OVERRIDE",
                        "line": line_no,
                        "addr": f"0x{addr:03X}",
                        "value": f"0x{val:02X}",
                        "message": f"寄存器 0x{addr:03X} 在第 {prev_line} 行已写 0x{prev_val:02X}，第 {line_no} 行又覆写 0x{val:02X}，请确认意图。",
                    }
                )
        seen_writes[addr] = (line_no, val)

    return {
        "file": fpath.relative_to(root).as_posix(),
        "total_entries": len(entries),
        "finding_count": len(findings),
        "passed": len(findings) == 0,
        "entries": entries,
        "findings": findings,
    }


def generate_debug_cli_patch(
    command_name: str,
    description: str,
    query_fields: list[str],
    *,
    repo_root: str | Path,
    target_file: str = "cli/debug_cmd_registry.c",
) -> dict[str, Any]:
    """按既有 REGISTER_DEBUG_CMD 规范生成测试分支调试回显命令的 Unified Diff 补丁（绝不直接修改主干文件）。"""
    clean_cmd = (command_name or "").strip().lower()
    if not _SAFE_CMD_NAME_RE.match(clean_cmd):
        raise ValueError(
            f"调试命令名不合法（仅允许小写字母/数字/下划线且以字母开头）: {command_name!r}"
        )
    root = resolve_safe_repo_root(repo_root)
    fpath = _resolve_safe_subpath(root, target_file)
    if not fpath.exists() or not fpath.is_file():
        raise FileNotFoundError(f"调试命令注册表文件不存在: {target_file}")

    orig_text = fpath.read_text(encoding="utf-8")
    if f'"{clean_cmd}"' in orig_text:
        raise ValueError(f"调试命令 '{clean_cmd}' 已存在于 {target_file} 中，避免重复注册")

    raw_desc = re.sub(r'["\\\r\n]+', " ", (description or f"Query {clean_cmd} telemetry").strip())
    if len(raw_desc) > 160:
        cut = raw_desc[:160].rsplit(" ", 1)[0].strip()
        safe_desc = cut if len(cut) >= 40 else raw_desc[:160].strip()
    else:
        safe_desc = raw_desc
    safe_fields = [
        cleaned
        for f in (query_fields or ["status"])
        if (cleaned := re.sub(r"[^A-Za-z0-9_.:-]", "", str(f)).strip())
    ][:8]
    if not safe_fields:
        safe_fields = ["status"]

    fn_name = f"cmd_{clean_cmd}"
    print_lines = "\n".join(
        f'    printf("[DEBUG][{clean_cmd}] {fld}=0x%02X\\n", (unsigned)0x00);'
        for fld in safe_fields
    )
    new_fn_block = (
        f"static int {fn_name}(int argc, const char **argv) {{\n"
        f"    (void)argc;\n"
        f"    (void)argv;\n"
        f"{print_lines}\n"
        f"    return 0;\n"
        f"}}\n\n"
    )
    reg_line = f'    REGISTER_DEBUG_CMD("{clean_cmd}", "{safe_desc}", {fn_name}),\n'

    anchor_arr = "static const debug_cmd_entry_t g_debug_cmds[] = {"
    if anchor_arr not in orig_text:
        raise ValueError(f"未在 {target_file} 中找到 g_debug_cmds 注册数组锚点")

    updated = orig_text.replace(anchor_arr, new_fn_block + anchor_arr, 1)
    # 精准定位 g_debug_cmds[] 自身结束符 "};"（而非文件末尾其他结构体结束符）
    arr_pos = updated.find(anchor_arr)
    closing_idx = updated.find("};", arr_pos) if arr_pos >= 0 else -1
    if closing_idx < 0:
        raise ValueError(f"未在 {target_file} 中找到注册数组结束符")
    updated = updated[:closing_idx] + reg_line + updated[closing_idx:]

    rel = fpath.relative_to(root).as_posix()
    diff_lines = list(
        difflib.unified_diff(
            orig_text.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
            n=3,
        )
    )
    patch_text = "".join(diff_lines)
    return {
        "command_name": clean_cmd,
        "function_name": fn_name,
        "target_file": rel,
        "target_branch": "test_debug_branch",
        "patch_filename": f"debug_cli_{clean_cmd}.patch",
        "unified_diff": patch_text,
        "fields": safe_fields,
    }


def search_codebase_symbols(
    module_filter: str = "",
    *,
    repo_root: str | Path,
) -> dict[str, Any]:
    """扫描授权 C 代码仓，汇总模块文件、函数列表、已注册调试命令及告警上报点。"""
    root = resolve_safe_repo_root(repo_root)
    flt = (module_filter or "").strip().lower()

    modules: list[dict[str, Any]] = []
    for fpath in sorted(root.rglob("*")):
        if (
            fpath.suffix.lower() not in _C_EXTENSIONS
            or ".git" in fpath.parts
            or not _is_safe_repo_file(root, fpath)
        ):
            continue
        rel = fpath.relative_to(root).as_posix()
        if flt and flt not in rel.lower():
            continue
        text = fpath.read_text(encoding="utf-8", errors="replace")
        funcs: list[str] = []
        for ln in text.splitlines():
            s = ln.strip()
            if s.startswith(("//", "/*", "*", "#", "if ", "for ", "while ", "switch ")):
                continue
            m = _FUNC_SIG_RE.match(s)
            if m and m.group(1) not in funcs:
                funcs.append(m.group(1))
        debug_cmds = [m.group(1) for m in _DEBUG_CMD_REG_RE.finditer(text)]
        alarms = sorted(set(_ALARM_MACRO_RE.findall(text)))
        modules.append(
            {
                "file": rel,
                "functions": funcs,
                "debug_commands": debug_cmds,
                "alarm_macros": alarms,
            }
        )

    return {
        "repo_root": str(root.as_posix()),
        "module_filter": flt,
        "file_count": len(modules),
        "modules": modules,
    }
