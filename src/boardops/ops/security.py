"""企业级安全上下文、Chunk 级 ACL 元数据策略与高危写工具 HMAC 审批令牌模块。"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Any

from pydantic import BaseModel

_APPROVAL_NONCE_LOCK = threading.Lock()
_USED_APPROVAL_NONCES: dict[str, float] = {}

# 高危硬件写操作映射表：所有键严格与 VALID_ROOT_CATEGORIES 对齐，避免不可达修复动作
HIGH_RISK_REMEDIATION_MAP: dict[str, dict[str, str]] = {
    "SPI_WRITE_LOCKED": {
        "action_name": "sim_unlock_spi_lock",
        "risk_level": "HIGH",
        "description": "解除 LMK04828 SPI 写保护锁寄存器 (0x143) 并重载 PLL 配置",
    },
    "PLL_VCO_CAL_FAIL": {
        "action_name": "sim_unlock_spi_lock",
        "risk_level": "HIGH",
        "description": "重新校准 LMK04828 PLL1/PLL2 环路并执行软复位重锁",
    },
    "PLL_HOLDOVER_SATURATION": {
        "action_name": "sim_unlock_spi_lock",
        "risk_level": "HIGH",
        "description": "重新校准 LMK04828 Holdover DAC 并触发 PLL1/PLL2 重锁",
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
    "I2C_BUS_STUCK_DEADLOCK": {
        "action_name": "sim_reset_power_rail",
        "risk_level": "HIGH",
        "description": "触发 I2C 总线 9-Clock 脉冲解锁并复位电源管理控制器",
    },
    "SERDES_CDR_CHANNEL_LOSS": {
        "action_name": "sim_retimer_cdr_retrain",
        "risk_level": "MEDIUM",
        "description": "重载 DS125DF1610 CTLE/DFE 均衡参数并触发高速 SerDes CDR 重训练",
    },
}


class ACLContext(BaseModel):
    """多租户 + 部门 + 密级安全上下文（默认最小权限，贯穿检索前置过滤与 5 维缓存隔离）。"""

    tenant_id: str = "default"
    user_dept: str = "guest"
    security_clearance: int = 0  # 0=公开芯片手册, 1=内部SOP/BOM, 2=机密ECN/复盘
    role: str = "guest"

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
    """在本地 BM25 / 回退检索路径中严格 Fail-Closed 执行与 Qdrant 一致的 Chunk 级 ACL 校验。"""
    if acl is None:
        return False
    raw_level = payload.get("security_level")
    # 缺失密级元数据按最高密级 2 Fail-Closed 处理，防止未标密文档泄露
    chunk_level = 2 if raw_level is None else int(raw_level)
    if chunk_level > acl.security_clearance:
        return False
    chunk_tenant = payload.get("tenant_id")
    if chunk_tenant and str(chunk_tenant) != acl.tenant_id:
        return False
    allowed_depts = payload.get("allowed_depts")
    if acl.user_dept.lower() == "admin":
        return True
    if not allowed_depts:
        return False
    return acl.user_dept.lower() in {str(d).lower() for d in allowed_depts}


def mint_approval_token(
    secret: str,
    *,
    thread_id: str,
    action_name: str,
    target_device: str,
    approver: str,
    idempotency_key: str = "",
    ttl_sec: int = 900,
) -> str:
    """签发带过期时间、随机 jti、幂等键与目标器件精确绑定的短效 HMAC-SHA256 审批令牌。"""
    exp_ts = int(time.time()) + ttl_sec
    safe_approver = approver.replace(".", "_").replace("|", "_").strip() or "oncall_lead"
    nonce = secrets.token_hex(8)
    canonical = f"{thread_id}|{action_name}|{target_device}|{safe_approver}|{idempotency_key}|{nonce}|{exp_ts}"
    sig = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{exp_ts}.{safe_approver}.{nonce}.{sig}"


def verify_approval_token(
    secret: str,
    token: str,
    *,
    thread_id: str,
    action_name: str,
    target_device: str,
    idempotency_key: str = "",
    consume_once: bool = False,
) -> tuple[bool, str]:
    """校验高危写工具收到的审批令牌是否合法、未过期、与参数绑定且未被跨幂等键重放。"""
    if not token:
        return False, "审批令牌格式非法或缺失"
    parts = token.split(".")
    if len(parts) != 4:
        return False, "审批令牌格式非法或缺失"
    exp_str, approver, nonce, provided_sig = parts
    try:
        exp_ts = int(exp_str)
    except ValueError:
        return False, "审批令牌时间戳非法"
    now = time.time()
    if now > exp_ts:
        return False, "审批令牌已过期"
    canonical = f"{thread_id}|{action_name}|{target_device}|{approver}|{idempotency_key}|{nonce}|{exp_ts}"
    expected_sig = hmac.new(
        secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        return False, "审批令牌 HMAC 签名校验失败（疑似伪造或参数不匹配）"
    if consume_once:
        nonce_key = f"{nonce}:{idempotency_key}"
        with _APPROVAL_NONCE_LOCK:
            if len(_USED_APPROVAL_NONCES) > 4096:
                for k, v in list(_USED_APPROVAL_NONCES.items()):
                    if v <= now:
                        _USED_APPROVAL_NONCES.pop(k, None)
            # 同一 nonce 禁止换用不同 idempotency_key 重放；同 idempotency_key 重放由幂等缓存接管
            for used_k, used_exp in _USED_APPROVAL_NONCES.items():
                if used_exp > now and used_k.startswith(f"{nonce}:") and used_k != nonce_key:
                    return False, "审批令牌已被用于其他幂等键，禁止跨操作重放"
            _USED_APPROVAL_NONCES[nonce_key] = float(exp_ts)
    return True, approver


def get_remediation_plan(root_category: str) -> dict[str, str] | None:
    """若根因故障分类存在对应的高危硬件写修复动作，则返回动作定义。"""
    return HIGH_RISK_REMEDIATION_MAP.get(root_category)
