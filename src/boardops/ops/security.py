"""企业级安全上下文、Chunk 级 ACL 元数据策略与高危写工具 HMAC 审批令牌模块。"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

from pydantic import BaseModel

# 高危硬件写操作映射表：诊断结论命中下列故障分类且启用 require_approval=True 时，
# LangGraph 状态机通过 interrupt() 挂起等待值班工程师人工审批，审批通过后才签发 HMAC 令牌调用写工具。
HIGH_RISK_REMEDIATION_MAP: dict[str, dict[str, str]] = {
    "SPI_WRITE_LOCKED": {
        "action_name": "sim_unlock_spi_lock",
        "risk_level": "HIGH",
        "description": "解除 LMK04828 SPI 写保护锁寄存器 (0x143) 并重载 PLL 配置",
    },
    "CLK_PLL_UNLOCK": {
        "action_name": "sim_unlock_spi_lock",
        "risk_level": "HIGH",
        "description": "重新校准 LMK04828 PLL1/PLL2 环路并执行软复位重锁",
    },
    "POWER_SEQ_TIMEOUT": {
        "action_name": "sim_reset_power_rail",
        "risk_level": "CRITICAL",
        "description": "对异常电源轨执行软复位与上电时序重同步 (UCD90120A)",
    },
    "PMBUS_OVERCURRENT_LATCH": {
        "action_name": "sim_reset_power_rail",
        "risk_level": "CRITICAL",
        "description": "清除 UCD90120A PMBus 过流锁存标志并恢复受控电源轨输出",
    },
    "I2C_BUS_DEADLOCK": {
        "action_name": "sim_reset_power_rail",
        "risk_level": "HIGH",
        "description": "触发 I2C 总线 9-Clock 脉冲解锁并复位电源管理控制器",
    },
    "CDR_UNLOCK_HIGH_LOSS": {
        "action_name": "sim_retimer_cdr_retrain",
        "risk_level": "MEDIUM",
        "description": "重载 DS125DF1610 CTLE/DFE 均衡参数并触发高速 SerDes CDR 重训练",
    },
}


class ACLContext(BaseModel):
    """多租户 + 部门 + 密级安全上下文（贯穿检索前置过滤与 5 维缓存隔离）。"""

    tenant_id: str = "default"
    user_dept: str = "admin"
    security_clearance: int = 2  # 0=公开芯片手册, 1=内部SOP/BOM, 2=机密ECN/复盘
    role: str = "oncall_admin"

    @property
    def acl_hash(self) -> str:
        raw = f"{self.tenant_id}|{self.user_dept.lower()}|{self.security_clearance}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def infer_document_acl(
    source_file: str,
    doc_type: str = "datasheet_pdf",
    subsystem: str = "general",
) -> tuple[list[str], int]:
    """根据文档来源和类型自动分配 Chunk 级 ACL 部门白名单与密级（0/1/2）。"""
    low = source_file.lower()
    if "ecn_" in low or "errata.docx" in low:
        return ["rf_hw", "baseband", "oncall", "admin"], 2
    if "postmortem" in low:
        return ["oncall", "rf_hw", "admin"], 2
    if doc_type == "datasheet_pdf" or low.endswith(".pdf"):
        return ["public", "guest", "rf_hw", "baseband", "oncall", "ops", "hw_qa", "admin"], 0
    if "sop" in low or doc_type == "oncall_sop":
        return ["oncall", "rf_hw", "baseband", "ops", "admin"], 1
    if subsystem in {"clock", "power", "serdes", "fpga"}:
        return ["rf_hw", "baseband", "oncall", "hw_qa", "admin"], 1
    return ["rf_hw", "baseband", "oncall", "ops", "admin"], 1


def chunk_allowed_for_acl(payload: dict[str, Any], acl: ACLContext | None) -> bool:
    """在本地 BM25 / 回退检索路径中也强制执行与 Qdrant 一致的 Chunk 级 ACL 校验。"""
    if acl is None:
        return True
    chunk_level = int(payload.get("security_level", 0))
    if chunk_level > acl.security_clearance:
        return False
    allowed_depts = payload.get("allowed_depts")
    if not allowed_depts:
        return True
    if acl.user_dept.lower() == "admin":
        return True
    return acl.user_dept.lower() in {str(d).lower() for d in allowed_depts}


def mint_approval_token(
    secret: str,
    *,
    thread_id: str,
    action_name: str,
    target_device: str,
    approver: str,
    ttl_sec: int = 900,
) -> str:
    """签发带过期时间与操作绑定的短效 HMAC-SHA256 写操作审批令牌。"""
    exp_ts = int(time.time()) + ttl_sec
    safe_approver = approver.replace(".", "_").replace("|", "_").strip() or "oncall_lead"
    canonical = f"{thread_id}|{action_name}|{target_device}|{safe_approver}|{exp_ts}"
    sig = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{exp_ts}.{safe_approver}.{sig}"


def verify_approval_token(
    secret: str,
    token: str,
    *,
    thread_id: str,
    action_name: str,
    target_device: str,
) -> tuple[bool, str]:
    """校验高危写工具收到的审批令牌是否合法、未过期且与目标器件/动作精确绑定。"""
    if not token or token.count(".") != 2:
        return False, "审批令牌格式非法或缺失"
    exp_str, approver, provided_sig = token.split(".", 2)
    try:
        exp_ts = int(exp_str)
    except ValueError:
        return False, "审批令牌时间戳非法"
    if time.time() > exp_ts:
        return False, "审批令牌已过期"
    canonical = f"{thread_id}|{action_name}|{target_device}|{approver}|{exp_ts}"
    expected_sig = hmac.new(
        secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        return False, "审批令牌 HMAC 签名校验失败（疑似伪造或参数不匹配）"
    return True, approver


def get_remediation_plan(root_category: str) -> dict[str, str] | None:
    """若根因故障分类存在对应的高危硬件写修复动作，则返回动作定义。"""
    return HIGH_RISK_REMEDIATION_MAP.get(root_category)
