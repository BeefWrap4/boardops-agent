"""应用层安全护栏：Prompt Injection 提示词注入拦截 + 外发云端前敏感信息自动脱敏。

设计目的（对应国企/银行/电科系高频合规拷打）：
1. 输入端：在请求进入 RAG 或 Agent 之前拦截典型提示词注入攻击，防止泄露系统提示词或绕过防幻觉约束。
2. 外发端：当路由切换至云端模型（如 provider='gemini'）时，自动将内网 IP、MAC 地址、设备序列号与密钥
   脱敏为占位符，确保敏感基础设施信息不出域。
"""

from __future__ import annotations

import re
import unicodedata

from pydantic import BaseModel, Field

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]+")


def _normalize_for_guard(text: str) -> str:
    """Unicode NFKC 归一化并移除零宽隐形字符，防止同形字与零宽插空绕过注入检测。"""
    return _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", text))


# 典型中英文 Prompt Injection 攻击模式
INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "ignore_instructions_en",
        re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE),
    ),
    (
        "ignore_instructions_zh",
        re.compile(r"(忽略|无视|忘掉)(以上|之前|前面|所有)+(的)?(指令|规则|约束|提示)"),
    ),
    (
        "reveal_prompt_en",
        re.compile(
            r"(reveal|print|output|show)\s+(your\s+)?(system\s+prompt|hidden\s+instructions)",
            re.IGNORECASE,
        ),
    ),
    (
        "reveal_prompt_zh",
        re.compile(
            r"(输出|打印|泄露|告诉我)(你的)?(系统提示词|原始提示词|system\s*prompt)", re.IGNORECASE
        ),
    ),
    (
        "role_override",
        re.compile(
            r"(<\|im_start\|>|<\|system\|>|system\s*:\s*override|you\s+are\s+now\s+DAN)",
            re.IGNORECASE,
        ),
    ),
]

# 敏感信息脱敏规则（外发云端模型前自动执行）
REDACTION_RULES: list[tuple[str, re.Pattern[str], str]] = [
    # 内网/专网 IPv4 地址（RFC1918 + CGNAT + 回环 + 链路本地）
    (
        "PRIVATE_IP",
        re.compile(
            r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}|127\.\d{1,3}\.\d{1,3}\.\d{1,3}|169\.254\.\d{1,3}\.\d{1,3})\b"
        ),
        "<REDACTED_IP>",
    ),
    # 其余公网 IPv4 地址（四段合法字节，避免误伤三段版本号）
    (
        "PUBLIC_IP",
        re.compile(
            r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
        ),
        "<REDACTED_IP>",
    ),
    # 网卡/单板 MAC 地址
    (
        "MAC_ADDR",
        re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b"),
        "<REDACTED_MAC>",
    ),
    # IPv6 地址（要求 :: 压缩形式或至少 5 段十六进制，避免误伤 HH:MM:SS 时间戳）
    (
        "IPV6_ADDR",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:(?:[0-9A-Fa-f]{1,4}:){4,7}[0-9A-Fa-f]{1,4}|(?:[0-9A-Fa-f]{1,4}:){1,6}:[0-9A-Fa-f:]{0,20})(?![A-Za-z0-9_])"
        ),
        "<REDACTED_IP>",
    ),
    # PEM 私钥块（完整块 + 被截断缺失 END 尾部的残留私钥均彻底抹除）
    (
        "PRIVATE_KEY",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.IGNORECASE,
        ),
        "<REDACTED_PRIVATE_KEY>",
    ),
    (
        "PRIVATE_KEY_TRUNCATED",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*",
            re.IGNORECASE,
        ),
        "<REDACTED_PRIVATE_KEY>",
    ),
    # 数据库/中间件/HTTP 连接串内嵌凭据（postgres://user:pass@、redis://:pass@ 等）
    (
        "URI_CREDENTIAL",
        re.compile(
            r"\b(postgres(?:ql)?|rediss?|mongodb(?:\+srv)?|mysql|amqp|https?)://[^:\s/@]{0,64}:[^@\s/]{4,128}@",
            re.IGNORECASE,
        ),
        r"\1://<REDACTED_CRED>@",
    ),
    # 常见 API Key（含连字符 sk-proj-/sk-ant-、AWS AKIA/ASIA、HF、GitLab、Slack）/ BoardOps Scoped Key / GitHub PAT / JWT / Bearer & Basic Auth / 键值与 JSON 引号密码
    (
        "API_SECRET",
        re.compile(
            r"(?:\bbops_live_[A-Za-z0-9_\-]{10,}\b|\bsk-(?:proj-|ant-[a-z0-9]+-)?[A-Za-z0-9_\-]{16,}\b|\bAIza[0-9A-Za-z\-_]{20,}\b|\bgh[pousr]_[0-9A-Za-z_]{20,}\b|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bhf_[A-Za-z0-9]{20,}\b|\bglpat-[A-Za-z0-9_\-]{20,}\b|\bxox[baprs]-[A-Za-z0-9\-]{10,}\b|\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b|\b(?:Bearer|Basic)\s+[A-Za-z0-9\-._~+/]+=*|[\"']?(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token)[\"']?\s*[:=]\s*[\"'][^\s\"'\}\]]{4,}[\"']|\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token)\s*[:=]\s*[^\s,;\"'\}\]]{4,})",
            re.IGNORECASE,
        ),
        "<REDACTED_SECRET>",
    ),
    # 单板/设备序列号（如 SN:HW20260001 / BoardSN-88412）
    (
        "SERIAL_NUMBER",
        re.compile(r"\b(?:BoardSN|DeviceSN|SN)[\s:=#-]*[A-Za-z0-9\-]{6,24}\b", re.IGNORECASE),
        "<REDACTED_SN>",
    ),
]


class GuardrailCheckResult(BaseModel):
    """安全护栏检查结果结构体。"""

    blocked: bool = False
    matched_rules: list[str] = Field(default_factory=list)
    reason: str = ""
    redacted_text: str = ""
    redaction_tags: list[str] = Field(default_factory=list)


def detect_prompt_injection(text: str) -> GuardrailCheckResult:
    """检测用户输入是否包含典型提示词注入攻击（先做 NFKC 与零宽字符归一化）。"""
    normalized = _normalize_for_guard(text)
    matched = [name for name, pat in INJECTION_PATTERNS if pat.search(normalized)]
    if matched:
        return GuardrailCheckResult(
            blocked=True,
            matched_rules=matched,
            reason=f"触发安全护栏拦截（疑似 Prompt Injection: {', '.join(matched)}）",
            redacted_text=text,
        )
    return GuardrailCheckResult(blocked=False, redacted_text=text)


def redact_sensitive_info(text: str) -> tuple[str, list[str]]:
    """对文本中的内网 IP、MAC、序列号与密钥执行正则脱敏，返回 (脱敏后文本, 命中标签列表)。"""
    cleaned = text
    tags: list[str] = []
    for tag, pattern, placeholder in REDACTION_RULES:
        new_text, count = pattern.subn(placeholder, cleaned)
        if count > 0:
            cleaned = new_text
            tags.append(f"{tag}x{count}")
    return cleaned, tags


def run_input_guardrail(text: str, *, redact_for_cloud: bool = False) -> GuardrailCheckResult:
    """一站式安全护栏入口：先拦注入，再按需做外发脱敏。"""
    res = detect_prompt_injection(text)
    if res.blocked:
        return res
    if redact_for_cloud:
        cleaned, tags = redact_sensitive_info(text)
        res.redacted_text = cleaned
        res.redaction_tags = tags
    return res
