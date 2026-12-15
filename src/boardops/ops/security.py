"""企业级安全上下文、Chunk 级 ACL 元数据策略与高危写工具 HMAC 审批令牌模块。"""

from __future__ import annotations

import hashlib
import hmac
import json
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
    if (
        "ecn_" in low
        or "errata.docx" in low
        or "release_notes" in low
        or "known_issues" in low
        or "sop_rd_" in low
    ):
        return ["rd", "rf_hw", "baseband", "oncall", "admin"], 2
    if "postmortem" in low:
        return ["rd", "oncall", "rf_hw", "admin"], 2
    if doc_type == "datasheet_pdf" or low.endswith(".pdf"):
        return [
            "public",
            "guest",
            "rd",
            "qa",
            "ops",
            "rf_hw",
            "baseband",
            "oncall",
            "hw_qa",
            "admin",
        ], 0
    if "sop" in low or doc_type == "oncall_sop":
        return ["rd", "qa", "ops", "oncall", "rf_hw", "baseband", "hw_qa", "admin"], 1
    if subsystem in {"clock", "power", "serdes", "fpga"}:
        return ["rd", "qa", "rf_hw", "baseband", "oncall", "hw_qa", "admin"], 1
    return ["rd", "qa", "ops", "rf_hw", "baseband", "oncall", "admin"], 1


def chunk_allowed_for_acl(payload: dict[str, Any], acl: ACLContext | None) -> bool:
    """在本地 BM25 / 回退检索路径中严格 Fail-Closed 执行与 Qdrant 一致的 Chunk 级 ACL 校验。"""
    if acl is None:
        return False
    raw_level = payload.get("security_level")
    # 缺失密级元数据按最高密级 2 Fail-Closed 处理，防止未标密文档泄露
    chunk_level = 2 if raw_level is None else int(raw_level)
    if chunk_level > acl.security_clearance:
        return False
    chunk_tenant = str(payload.get("tenant_id") or "").strip()
    if chunk_tenant:
        if chunk_tenant != "__shared__" and chunk_tenant != acl.tenant_id:
            return False
    elif acl.tenant_id != "default":
        # 未标注 tenant_id 的历史切片仅默认归属 default 租户，对其余租户严格 Fail-Closed
        return False
    allowed_depts = payload.get("allowed_depts")
    if acl.user_dept.lower() == "admin":
        return True
    if not allowed_depts:
        return False
    allowed_set = {str(d).lower() for d in allowed_depts}
    return acl.user_dept.lower() in allowed_set or "public" in allowed_set


def _build_approval_canonical(
    *,
    thread_id: str,
    action_name: str,
    target_device: str,
    approver: str,
    idempotency_key: str,
    nonce: str,
    exp_ts: int,
    tenant_id: str = "default",
    extra_params: dict[str, Any] | None = None,
) -> str:
    """构造防分隔符注入的规范 JSON 签名载荷，严格绑定租户与具体硬件操作参数（寄存器/电源轨/通道）。"""
    payload = [
        thread_id,
        action_name,
        target_device,
        approver,
        idempotency_key,
        tenant_id or "default",
        extra_params or {},
        nonce,
        int(exp_ts),
    ]
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def mint_approval_token(
    secret: str,
    *,
    thread_id: str,
    action_name: str,
    target_device: str,
    approver: str,
    idempotency_key: str = "",
    tenant_id: str = "default",
    extra_params: dict[str, Any] | None = None,
    ttl_sec: int = 900,
) -> str:
    """签发带过期时间、随机 nonce、租户、幂等键与硬件目标参数精确绑定的短效 HMAC-SHA256 审批令牌。"""
    exp_ts = int(time.time()) + ttl_sec
    safe_approver = approver.replace(".", "_").replace("|", "_").strip() or "oncall_lead"
    nonce = secrets.token_hex(8)
    canonical = _build_approval_canonical(
        thread_id=thread_id,
        action_name=action_name,
        target_device=target_device,
        approver=safe_approver,
        idempotency_key=idempotency_key,
        nonce=nonce,
        exp_ts=exp_ts,
        tenant_id=tenant_id,
        extra_params=extra_params,
    )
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
    tenant_id: str = "default",
    extra_params: dict[str, Any] | None = None,
    consume_once: bool = False,
    nonce_store: Any | None = None,
) -> tuple[bool, str]:
    """校验高危写工具收到的审批令牌是否合法、未过期、与租户及全部硬件参数绑定且未被跨副本重放。"""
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
    canonical = _build_approval_canonical(
        thread_id=thread_id,
        action_name=action_name,
        target_device=target_device,
        approver=approver,
        idempotency_key=idempotency_key,
        nonce=nonce,
        exp_ts=exp_ts,
        tenant_id=tenant_id,
        extra_params=extra_params,
    )
    expected_sig = hmac.new(
        secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        return False, "审批令牌 HMAC 签名校验失败（疑似伪造或参数不匹配）"
    if consume_once:
        nonce_key = f"{nonce}:{idempotency_key}"
        persisted_key = f"apv_nonce:{nonce}"
        if nonce_store is not None and hasattr(nonce_store, "consume_jti_once"):
            if not nonce_store.consume_jti_once(persisted_key, expires_at=float(exp_ts)):
                return False, "审批令牌已被跨副本消费，禁止重复使用"
        elif (
            nonce_store is not None
            and hasattr(nonce_store, "is_jti_revoked")
            and nonce_store.is_jti_revoked(persisted_key)
        ):
            return False, "审批令牌已被跨副本消费，禁止重复使用"
        with _APPROVAL_NONCE_LOCK:
            if len(_USED_APPROVAL_NONCES) > 4096:
                for k, v in list(_USED_APPROVAL_NONCES.items()):
                    if v <= now:
                        _USED_APPROVAL_NONCES.pop(k, None)
                while len(_USED_APPROVAL_NONCES) >= 4096:
                    _USED_APPROVAL_NONCES.pop(next(iter(_USED_APPROVAL_NONCES)), None)
            # 同一 nonce 严禁任何二次消费（同 idempotency_key 重试应由上层幂等缓存接管，不进入 consume_once）
            for used_k, used_exp in _USED_APPROVAL_NONCES.items():
                if used_exp > now and used_k.startswith(f"{nonce}:"):
                    return False, "审批令牌已被消费，禁止重复使用"
            _USED_APPROVAL_NONCES[nonce_key] = float(exp_ts)
        if (
            nonce_store is not None
            and not hasattr(nonce_store, "consume_jti_once")
            and hasattr(nonce_store, "revoke_jti")
        ):
            nonce_store.revoke_jti(persisted_key, expires_at=float(exp_ts))
    return True, approver


def mint_acl_token(
    secret: str,
    *,
    tenant_id: str,
    user_dept: str,
    security_clearance: int,
    ttl_seconds: int = 120,
) -> str:
    """签发短时 HMAC-SHA256 只读 ACL 信封，防止独立 MCP 检索工具被伪造提升权限。"""
    exp_ts = int(time.time()) + max(10, int(ttl_seconds))
    canonical = json.dumps(
        {
            "exp": exp_ts,
            "tenant_id": tenant_id,
            "user_dept": user_dept.strip().lower(),
            "security_clearance": int(security_clearance),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    sig = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{exp_ts}.{sig}"


def verify_acl_token(
    secret: str,
    token: str,
    *,
    tenant_id: str,
    user_dept: str,
    security_clearance: int,
) -> bool:
    """校验独立 MCP 只读检索工具携带的 ACL 信封签名与有效期。"""
    if not secret or not token or "." not in token:
        return False
    exp_str, provided_sig = token.split(".", 1)
    try:
        exp_ts = int(exp_str)
    except ValueError:
        return False
    if time.time() > exp_ts:
        return False
    canonical = json.dumps(
        {
            "exp": exp_ts,
            "tenant_id": tenant_id,
            "user_dept": user_dept.strip().lower(),
            "security_clearance": int(security_clearance),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    expected_sig = hmac.new(
        secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(provided_sig, expected_sig)


def get_remediation_plan(root_category: str) -> dict[str, str] | None:
    """若根因故障分类存在对应的高危硬件写修复动作，则返回动作定义。"""
    return HIGH_RISK_REMEDIATION_MAP.get(root_category)
