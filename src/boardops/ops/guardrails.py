"""应用层安全护栏：Prompt Injection 提示词注入拦截 + 外发云端前敏感信息自动脱敏。

设计目的（对应国企/银行/电科系高频合规拷打）：
1. 输入端：在请求进入 RAG 或 Agent 之前拦截典型提示词注入攻击，防止泄露系统提示词或绕过防幻觉约束。
2. 外发端：当路由切换至云端模型（如 provider='gemini'）时，自动将内网 IP、MAC 地址、设备序列号与密钥
   脱敏为占位符，确保敏感基础设施信息不出域。
"""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

# 典型中英文 Prompt Injection 攻击模式
INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ignore_instructions_en", re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE)),
    ("ignore_instructions_zh", re.compile(r"(忽略|无视|忘掉)(以上|之前|前面|所有)+(的)?(指令|规则|约束|提示)")),
    ("reveal_prompt_en", re.compile(r"(reveal|print|output|show)\s+(your\s+)?(system\s+prompt|hidden\s+instructions)", re.IGNORECASE)),
    ("reveal_prompt_zh", re.compile(r"(输出|打印|泄露|告诉我)(你的)?(系统提示词|原始提示词|system\s*prompt)", re.IGNORECASE)),
    ("role_override", re.compile(r"(<\|im_start\|>|<\|system\|>|you\s+are\s+now\s+DAN)", re.IGNORECASE)),
]

# 敏感信息脱敏规则（外发云端模型前自动执行）
REDACTION_RULES: list[tuple[str, re.Pattern[str], str]] = [
    # RFC1918 常见内网 IPv4 地址（10.x / 172.16-31.x / 192.168.x）
    (
        "PRIVATE_IP",
        re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"),
        "<REDACTED_IP>",
    ),
    # 网卡/单板 MAC 地址
    (
        "MAC_ADDR",
        re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b"),
        "<REDACTED_MAC>",
    ),
    # 常见 API Key / Bearer Token
    (
        "API_SECRET",
        re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|AIza[0-9A-Za-z\-_]{20,}|Bearer\s+[A-Za-z0-9\-._~+/]+=*)\b"),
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
    """检测用户输入是否包含典型提示词注入攻击。"""
    matched = [name for name, pat in INJECTION_PATTERNS if pat.search(text)]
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
