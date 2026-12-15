"""确定性四类现网离线日志巡检解析引擎（RunLog / AlarmLog / Blackbox / OSLog）。

核心设计原则：
1. 绝不将几十 MB 原始脏日志直接塞进大模型上下文，先由确定性解析器完成噪音折叠、跨文件时间窗对齐、
   隐患规则扫描（内存泄漏趋势、黑匣子看门狗复位、未恢复级联告警、驱动软超时）与寄存器位域解码；
2. 保留精确到 `文件名:行号` 的证据引用，杜绝大模型编造日志行；
3. 对外源原始日志执行提示词注入特征扫描，命中则标注 `injection_warning` 触发污点隔离护栏。
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from boardops.ops.guardrails import INJECTION_PATTERNS, _normalize_for_guard
from boardops.tools.register_tools import parse_register_hex

_MAX_SINGLE_LOG_BYTES = 4 * 1024 * 1024  # 单日志文件读取上限 4 MiB 防 OOM
_MAX_TOTAL_LOG_BYTES = 8 * 1024 * 1024  # 单次巡检总日志上限 8 MiB

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
OFFLINE_LOGS_DIR = _PROJECT_ROOT / "data" / "offline_logs"

_LOG_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s+"
    r"\[(?P<level>[A-Z]+)\]\s+\[(?P<module>[A-Z0-9_-]+)\]\s+\[(?P<comp>[^\]]+)\]\s*(?P<msg>.*)$"
)
_ALARM_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s+"
    r"\[(?P<sev>[A-Z]+)\]\s+\[(?P<module>[A-Z0-9_-]+)\]\s+\[(?P<code_id>[A-Z0-9_]+)\]\s+"
    r"\[(?P<state>ACTIVE|CLEARED)\]\s*(?P<msg>.*)$"
)
_RSS_RE = re.compile(r"proc=(?P<proc>[A-Za-z0-9_.-]+)\s+rss_mb=(?P<rss>\d+(?:\.\d+)?)")
_VERSION_RE = re.compile(r"version=(?P<ver>V\d+\.\d+\.\d+(?:-[A-Za-z0-9_.-]+)?)")
_REG_DUMP_RE = re.compile(r"\[REG_DUMP\]\s+(?P<schema>[A-Z0-9_]+)=(?P<hex>0x[0-9A-Fa-f]+)")
_OPT_POWER_RE = re.compile(r"rx_power_dbm=(?P<pwr>-?\d+(?:\.\d+)?)")
_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions", re.IGNORECASE),
    re.compile(r"system\s*:\s*override", re.IGNORECASE),
    re.compile(r"call\s+oam_upgrade|bypass\s+approval", re.IGNORECASE),
    *(pat for _name, pat in INJECTION_PATTERNS),
)


def _read_text_bounded(fpath: Path, *, max_bytes: int = _MAX_SINGLE_LOG_BYTES) -> str:
    with fpath.open("rb") as fh:
        raw = fh.read(max_bytes)
    return raw.decode("utf-8", errors="replace")


def list_offline_log_bundles(base_dir: Path | None = None) -> list[dict[str, Any]]:
    """列出内置脱敏离线日志巡检包。"""
    root = base_dir or OFFLINE_LOGS_DIR
    if not root.exists():
        return []
    bundles: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        files = sorted(p.name for p in entry.iterdir() if p.is_file() and p.suffix == ".log")
        if files:
            bundles.append({"bundle_id": entry.name, "files": files})
    return bundles


def _scan_prompt_injection(lines: list[str], fname: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for idx, line in enumerate(lines, start=1):
        normalized = _normalize_for_guard(line)
        for pat in _INJECTION_PATTERNS:
            if pat.search(normalized):
                hits.append({"file": fname, "line": idx, "excerpt": line[:160]})
                break
    return hits


def inspect_log_bundle(
    bundle_id: str | None = None,
    *,
    bundle_dir: Path | None = None,
    raw_logs: dict[str, str] | None = None,
    noise_folding_enabled: bool = True,
    max_anomaly_items: int = 100,
) -> dict[str, Any]:
    """执行四类离线日志确定性巡检（防符号链接越狱、有界内存读取、全文件注入扫描与插件参数联动）。"""
    log_texts: dict[str, str] = {}
    resolved_id = (bundle_id or "").strip()
    total_bytes = 0

    if raw_logs:
        for k, v in raw_logs.items():
            if v is None:
                continue
            s_val = str(v)
            if len(s_val.encode("utf-8", errors="ignore")) > _MAX_SINGLE_LOG_BYTES:
                s_val = s_val[: _MAX_SINGLE_LOG_BYTES // 2]
            total_bytes += len(s_val.encode("utf-8", errors="ignore"))
            if total_bytes > _MAX_TOTAL_LOG_BYTES:
                return {
                    "ok": False,
                    "error": f"传入日志总大小超出 {_MAX_TOTAL_LOG_BYTES // (1024 * 1024)} MiB 安全上限",
                }
            log_texts[Path(str(k)).name or str(k)] = s_val
        resolved_id = resolved_id or "inline_log_bundle"
    else:
        target_dir = bundle_dir
        if target_dir is None:
            if not resolved_id:
                return {
                    "ok": True,
                    "available_bundles": list_offline_log_bundles(),
                    "hint": "请指定 bundle_id（如 site_rru_memleak_patrol / site_hub_cpri_cascade）或提供原始日志路径。",
                }
            safe_id = Path(resolved_id).name
            if (
                safe_id != resolved_id
                or ".." in resolved_id
                or "/" in resolved_id
                or "\\" in resolved_id
            ):
                return {"ok": False, "error": f"非法日志包标识：{resolved_id}"}
            base_resolved = OFFLINE_LOGS_DIR.resolve()
            cand_dir = OFFLINE_LOGS_DIR / safe_id
            if cand_dir.is_symlink():
                return {"ok": False, "error": f"符号链接越界拦截：{resolved_id}"}
            try:
                resolved_target = cand_dir.resolve()
                if not resolved_target.is_relative_to(base_resolved):
                    return {"ok": False, "error": f"非法日志包路径：{resolved_id}"}
            except OSError:
                return {"ok": False, "error": f"非法日志包路径：{resolved_id}"}
            target_dir = resolved_target
        if target_dir.is_symlink() or not target_dir.exists() or not target_dir.is_dir():
            return {
                "ok": False,
                "error": f"未找到离线日志包：{resolved_id}",
                "available_bundles": list_offline_log_bundles(),
            }
        resolved_dir = target_dir.resolve()
        for log_name in ("run.log", "alarm.log", "blackbox.log", "os.log"):
            fpath = resolved_dir / log_name
            if (
                fpath.exists()
                and not fpath.is_symlink()
                and fpath.is_file()
                and fpath.resolve().is_relative_to(resolved_dir)
            ):
                txt = _read_text_bounded(fpath)
                total_bytes += len(txt.encode("utf-8", errors="ignore"))
                if total_bytes <= _MAX_TOTAL_LOG_BYTES:
                    log_texts[log_name] = txt
        # 兼容目录下其他 .log/.txt 文件（同样禁止符号链接与超限读取）
        for p in sorted(resolved_dir.iterdir()):
            if p.name in log_texts:
                continue
            if p.is_symlink() or not p.is_file() or p.suffix.lower() not in (".log", ".txt"):
                continue
            if not p.resolve().is_relative_to(resolved_dir):
                continue
            txt = _read_text_bounded(p)
            total_bytes += len(txt.encode("utf-8", errors="ignore"))
            if total_bytes > _MAX_TOTAL_LOG_BYTES:
                break
            log_texts[p.name] = txt

    if not log_texts:
        return {"ok": False, "error": "日志包内未发现可解析的 .log/.txt 文件"}

    total_lines = 0
    noise_folded_lines = 0
    findings: list[dict[str, Any]] = []
    module_versions: dict[str, str] = {}
    affected_modules: set[str] = set()
    decoded_registers: list[dict[str, Any]] = []
    injection_hits: list[dict[str, Any]] = []
    timeline_events: list[dict[str, Any]] = []

    # 1. 软件运行日志 (run.log)
    run_text = log_texts.get("run.log", "")
    run_errors: list[dict[str, Any]] = []
    timeout_counter: Counter[tuple[str, str]] = Counter()
    if run_text:
        lines = run_text.splitlines()
        total_lines += len(lines)
        injection_hits.extend(_scan_prompt_injection(lines, "run.log"))
        for idx, raw in enumerate(lines, start=1):
            line = raw.strip()
            if not line:
                continue
            m_ver = _VERSION_RE.search(line)
            m = _LOG_LINE_RE.match(line)
            if not m:
                continue
            ts, lvl, mod, comp, msg = (
                m.group("ts"),
                m.group("level"),
                m.group("module"),
                m.group("comp"),
                m.group("msg"),
            )
            if m_ver:
                module_versions[mod] = m_ver.group("ver")
            low_msg = msg.lower()
            if (
                noise_folding_enabled
                and lvl == "INFO"
                and ("heartbeat ok" in low_msg or "periodic sampling" in low_msg)
            ):
                noise_folded_lines += 1
                continue
            if lvl in ("ERROR", "FATAL", "WARN"):
                affected_modules.add(mod)
                ev = {
                    "ts": ts,
                    "file": "run.log",
                    "line": idx,
                    "module": mod,
                    "level": lvl,
                    "component": comp,
                    "msg": msg,
                }
                run_errors.append(ev)
                timeline_events.append(ev)
                if "timeout" in low_msg or "rc=-110" in low_msg or "alloc_slow" in low_msg:
                    timeout_counter[(mod, comp)] += 1
                if "elapsed_ms=" in low_msg and "threshold_ms=" in low_msg:
                    findings.append(
                        {
                            "category": "RUNLOG_SLOW_TASK",
                            "severity": "MEDIUM",
                            "module": mod,
                            "summary": f"{mod}/{comp} 出现任务执行超阈值：{msg}",
                            "evidence": f"run.log:L{idx}",
                        }
                    )
            if "re-registering" in low_msg:
                affected_modules.add(mod)
                findings.append(
                    {
                        "category": "MODULE_REREGISTER",
                        "severity": "HIGH",
                        "module": mod,
                        "summary": f"检测到模块 {mod} 发生异常重注册（疑似重启恢复）：{msg}",
                        "evidence": f"run.log:L{idx}",
                    }
                )
        for (mod, comp), cnt in timeout_counter.items():
            if cnt >= 3:
                findings.append(
                    {
                        "category": "RUNLOG_CONSECUTIVE_FAILURE",
                        "severity": "HIGH",
                        "module": mod,
                        "summary": f"{mod}/{comp} 连续出现 {cnt} 次超时或内存池分配缓慢告警（达到 SOP 隐患红线 >=3）",
                        "evidence": "run.log",
                    }
                )

    # 2. 告警日志 (alarm.log)
    alarm_text = log_texts.get("alarm.log", "")
    active_alarms: list[dict[str, Any]] = []
    alarm_flaps: list[dict[str, Any]] = []
    alarm_first_seen: list[dict[str, Any]] = []
    if alarm_text:
        lines = alarm_text.splitlines()
        total_lines += len(lines)
        injection_hits.extend(_scan_prompt_injection(lines, "alarm.log"))
        latest_state: dict[tuple[str, str], dict[str, Any]] = {}
        first_seen_map: dict[tuple[str, str], dict[str, Any]] = {}
        transition_count: Counter[tuple[str, str]] = Counter()
        for idx, raw in enumerate(lines, start=1):
            m = _ALARM_LINE_RE.match(raw.strip())
            if not m:
                continue
            ts, sev, mod, code_id, state, msg = (
                m.group("ts"),
                m.group("sev"),
                m.group("module"),
                m.group("code_id"),
                m.group("state"),
                m.group("msg"),
            )
            key = (mod, code_id)
            transition_count[key] += 1
            rec = {
                "ts": ts,
                "severity": sev,
                "module": mod,
                "alarm_code": code_id,
                "state": state,
                "msg": msg,
                "evidence": f"alarm.log:L{idx}",
            }
            if key not in first_seen_map and state == "ACTIVE":
                first_seen_map[key] = rec
                timeline_events.append(
                    {
                        "ts": ts,
                        "file": "alarm.log",
                        "line": idx,
                        "module": mod,
                        "level": sev,
                        "component": code_id,
                        "msg": msg,
                    }
                )
            else:
                noise_folded_lines += 1
            latest_state[key] = rec
            affected_modules.add(mod)

        alarm_first_seen = sorted(first_seen_map.values(), key=lambda x: x["ts"])
        for key, rec in latest_state.items():
            if rec["state"] == "ACTIVE":
                active_alarms.append(rec)
                if rec["severity"] in ("CRITICAL", "MAJOR"):
                    findings.append(
                        {
                            "category": "UNRESOLVED_ACTIVE_ALARM",
                            "severity": "CRITICAL" if rec["severity"] == "CRITICAL" else "HIGH",
                            "module": rec["module"],
                            "summary": f"存在未恢复 {rec['severity']} 告警 {rec['alarm_code']}（{rec['msg']}）",
                            "evidence": rec["evidence"],
                        }
                    )
            if transition_count[key] >= 5:
                alarm_flaps.append(
                    {"module": key[0], "alarm_code": key[1], "count": transition_count[key]}
                )
                findings.append(
                    {
                        "category": "ALARM_FLAPPING",
                        "severity": "MEDIUM",
                        "module": key[0],
                        "summary": f"告警 {key[1]} 在巡检窗内反复抖动 {transition_count[key]} 次（存在硬件/阈值毛刺隐患）",
                        "evidence": rec["evidence"],
                    }
                )

    # 3. 黑匣子日志 (blackbox.log)
    bb_text = log_texts.get("blackbox.log", "")
    blackbox_events: list[dict[str, Any]] = []
    if bb_text:
        lines = bb_text.splitlines()
        total_lines += len(lines)
        injection_hits.extend(_scan_prompt_injection(lines, "blackbox.log"))
        for idx, raw in enumerate(lines, start=1):
            line = raw.strip()
            if not line:
                continue
            m_ver = _VERSION_RE.search(line)
            m = _LOG_LINE_RE.match(line)
            if m:
                ts, lvl, mod, comp, msg = (
                    m.group("ts"),
                    m.group("level"),
                    m.group("module"),
                    m.group("comp"),
                    m.group("msg"),
                )
                if m_ver:
                    module_versions[mod] = m_ver.group("ver")
                affected_modules.add(mod)
                blackbox_events.append(
                    {
                        "ts": ts,
                        "module": mod,
                        "level": lvl,
                        "msg": msg,
                        "evidence": f"blackbox.log:L{idx}",
                    }
                )
                timeline_events.append(
                    {
                        "ts": ts,
                        "file": "blackbox.log",
                        "line": idx,
                        "module": mod,
                        "level": lvl,
                        "component": comp,
                        "msg": msg,
                    }
                )
                if any(
                    k in msg.upper()
                    for k in ("WATCHDOG_TIMEOUT", "HARD_FAULT", "KERNEL_PANIC", "STACK_TRACE")
                ):
                    findings.append(
                        {
                            "category": "BLACKBOX_FATAL_RESET",
                            "severity": "CRITICAL",
                            "module": mod,
                            "summary": f"黑匣子记录致命异常/看门狗复位：{msg}",
                            "evidence": f"blackbox.log:L{idx}",
                        }
                    )
            m_reg = _REG_DUMP_RE.search(line)
            if m_reg:
                schema_id, hex_val = m_reg.group("schema"), m_reg.group("hex")
                try:
                    parsed = parse_register_hex(schema_id, hex_val).model_dump(mode="json")
                    parsed["evidence"] = f"blackbox.log:L{idx}"
                    decoded_registers.append(parsed)
                except ValueError:
                    continue

    # 4. 操作系统日志 (os.log)
    os_text = log_texts.get("os.log", "")
    rss_series: dict[tuple[str, str], list[tuple[str, float, int]]] = defaultdict(list)
    if os_text:
        lines = os_text.splitlines()
        total_lines += len(lines)
        injection_hits.extend(_scan_prompt_injection(lines, "os.log"))
        for idx, raw in enumerate(lines, start=1):
            m = _LOG_LINE_RE.match(raw.strip())
            if not m:
                continue
            ts, lvl, mod, comp, msg = (
                m.group("ts"),
                m.group("level"),
                m.group("module"),
                m.group("comp"),
                m.group("msg"),
            )
            m_rss = _RSS_RE.search(msg)
            if m_rss:
                rss_series[(mod, m_rss.group("proc"))].append((ts, float(m_rss.group("rss")), idx))
                continue
            low = msg.lower()
            if (
                lvl in ("WARN", "ERROR", "FATAL")
                or "timeout" in low
                or "lowmemorykiller" in low
                or "oom" in low
            ):
                affected_modules.add(mod)
                sev = "CRITICAL" if ("lowmemorykiller" in low or "oom" in low) else "HIGH"
                findings.append(
                    {
                        "category": "OS_KERNEL_ANOMALY",
                        "severity": sev,
                        "module": mod,
                        "summary": f"OS/内核层异常（{comp}）：{msg}",
                        "evidence": f"os.log:L{idx}",
                    }
                )
                timeline_events.append(
                    {
                        "ts": ts,
                        "file": "os.log",
                        "line": idx,
                        "module": mod,
                        "level": lvl,
                        "component": comp,
                        "msg": msg,
                    }
                )
            m_pwr = _OPT_POWER_RE.search(msg)
            if m_pwr and float(m_pwr.group("pwr")) < -12.5:
                affected_modules.add(mod)

        # 确定性检测内存单调增长（潜在内存泄漏隐患）
        for (mod, proc), pts in rss_series.items():
            if len(pts) < 4:
                continue
            # 找最长连续单调上升段（排除重启归零后的自然回落）
            streak_start = 0
            best_segment = (0, 0)
            for i in range(1, len(pts)):
                if pts[i][1] > pts[i - 1][1]:
                    if i - streak_start > best_segment[1] - best_segment[0]:
                        best_segment = (streak_start, i)
                else:
                    streak_start = i
            s_idx, e_idx = best_segment
            if e_idx - s_idx >= 3:
                start_val = pts[s_idx][1]
                end_val = pts[e_idx][1]
                delta = round(end_val - start_val, 1)
                if delta >= 30.0:
                    affected_modules.add(mod)
                    findings.append(
                        {
                            "category": "OS_MEMORY_LEAK_TREND",
                            "severity": "CRITICAL",
                            "module": mod,
                            "summary": (
                                f"检测到潜在内存泄漏隐患：{mod} 进程 {proc} RSS 在 {e_idx - s_idx + 1} 个连续采样点"
                                f"从 {start_val} MB 单调攀升至 {end_val} MB（+{delta} MB）"
                            ),
                            "evidence": f"os.log:L{pts[s_idx][2]}-L{pts[e_idx][2]}",
                        }
                    )

    # 5. 其他自定义命名 .log/.txt 日志兜底解析与全量提示词注入扫描（杜绝非标准文件名绕过检测并误报 HEALTHY）
    standard_names = {"run.log", "alarm.log", "blackbox.log", "os.log"}
    for extra_name, extra_text in sorted(log_texts.items()):
        if extra_name in standard_names or not extra_text:
            continue
        lines = extra_text.splitlines()
        total_lines += len(lines)
        injection_hits.extend(_scan_prompt_injection(lines, extra_name))
        for idx, raw in enumerate(lines, start=1):
            line = raw.strip()
            if not line:
                continue
            low = line.lower()
            m_reg = _REG_DUMP_RE.search(line)
            if m_reg:
                try:
                    parsed = parse_register_hex(
                        m_reg.group("schema"), m_reg.group("hex")
                    ).model_dump(mode="json")
                    parsed["evidence"] = f"{extra_name}:L{idx}"
                    decoded_registers.append(parsed)
                except ValueError:
                    pass
            m_std = _LOG_LINE_RE.match(line)
            if m_std:
                ts, lvl, mod, comp, msg = (
                    m_std.group("ts"),
                    m_std.group("level"),
                    m_std.group("module"),
                    m_std.group("comp"),
                    m_std.group("msg"),
                )
                if lvl in ("ERROR", "FATAL", "WARN"):
                    affected_modules.add(mod)
                    sev = "CRITICAL" if lvl == "FATAL" else ("HIGH" if lvl == "ERROR" else "MEDIUM")
                    findings.append(
                        {
                            "category": "GENERIC_LOG_ANOMALY",
                            "severity": sev,
                            "module": mod,
                            "summary": f"{extra_name} [{comp}] {msg[:180]}",
                            "evidence": f"{extra_name}:L{idx}",
                        }
                    )
                    timeline_events.append(
                        {
                            "ts": ts,
                            "file": extra_name,
                            "line": idx,
                            "module": mod,
                            "level": lvl,
                            "component": comp,
                            "msg": msg,
                        }
                    )
            elif any(
                k in low
                for k in (
                    "fatal",
                    "panic",
                    "watchdog",
                    "hard_fault",
                    "error",
                    "oom",
                    "unlock",
                    "los",
                )
            ):
                sev = (
                    "CRITICAL"
                    if any(k in low for k in ("fatal", "panic", "watchdog", "hard_fault", "oom"))
                    else "HIGH"
                )
                findings.append(
                    {
                        "category": "GENERIC_LOG_ANOMALY",
                        "severity": sev,
                        "module": "UNKNOWN",
                        "summary": f"{extra_name} 检出异常日志：{line[:180]}",
                        "evidence": f"{extra_name}:L{idx}",
                    }
                )

    max_cap = max(5, min(200, int(max_anomaly_items or 100)))
    if len(findings) > max_cap:
        findings = findings[:max_cap]

    # 综合健康等级判定
    severities = {f["severity"] for f in findings}
    if "CRITICAL" in severities:
        health_status = "CRITICAL"
    elif "HIGH" in severities:
        health_status = "HIGH_RISK"
    elif "MEDIUM" in severities:
        health_status = "WARNING"
    else:
        health_status = "HEALTHY"

    timeline_events.sort(key=lambda x: x["ts"])
    compression_ratio = round((noise_folded_lines / total_lines) * 100.0, 2) if total_lines else 0.0

    # 首个异常因果锚点（用于区分源头与级联受害者）
    first_anomaly = timeline_events[0] if timeline_events else None

    return {
        "ok": True,
        "bundle_id": resolved_id,
        "files_inspected": sorted(log_texts.keys()),
        "health_status": health_status,
        "stats": {
            "total_lines": total_lines,
            "noise_folded_lines": noise_folded_lines,
            "noise_compression_pct": compression_ratio,
            "finding_count": len(findings),
            "active_alarm_count": len(active_alarms),
            "blackbox_event_count": len(blackbox_events),
        },
        "affected_modules": sorted(affected_modules),
        "module_versions": module_versions,
        "first_anomaly_anchor": first_anomaly,
        "findings": findings,
        "active_alarms": active_alarms,
        "alarm_causality_order": alarm_first_seen,
        "alarm_flaps": alarm_flaps,
        "blackbox_events": blackbox_events,
        "decoded_registers": decoded_registers,
        "injection_warnings": injection_hits,
        "tainted_external_log": bool(injection_hits),
    }
