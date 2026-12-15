"""动态模型供应商注册表服务：AES-256-GCM 凭据加密、SSRF 钉扎连通性探测与运行期热解析。"""

from __future__ import annotations

import ipaddress
import logging
import socket
import time
import uuid
from typing import Any
from urllib.parse import urlparse

from boardops.auth.crypto import decrypt_secret_json, encrypt_secret_json
from boardops.config import Settings, get_settings
from boardops.ops.net_guard import (
    build_pinned_httpx_client,
    is_metadata_or_link_local,
    is_restricted_non_global,
    sanitize_url_for_log,
    validate_and_resolve_all_ips,
)

logger = logging.getLogger(__name__)

VALID_PROVIDER_TYPES: frozenset[str] = frozenset({"local", "openai_compat", "minimax", "gemini"})

PROVIDER_PRESETS: list[dict[str, Any]] = [
    {
        "preset_id": "ollama_local",
        "label": "本地 Ollama（私有部署）",
        "provider_type": "local",
        "base_url": "http://127.0.0.1:11434/v1",
        "default_model": "qwen3:8b",
        "models": ["qwen3:8b", "qwen3:30b-a3b", "qwen2.5:14b"],
        "is_cloud": False,
        "requires_api_key": False,
    },
    {
        "preset_id": "vllm_lan",
        "label": "内网 vLLM / SGLang（私有部署）",
        "provider_type": "local",
        "base_url": "http://127.0.0.1:8000/v1",
        "default_model": "Qwen/Qwen3-8B",
        "models": ["Qwen/Qwen3-8B"],
        "is_cloud": False,
        "requires_api_key": False,
    },
    {
        "preset_id": "deepseek",
        "label": "DeepSeek 官方 API",
        "provider_type": "openai_compat",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "is_cloud": True,
        "requires_api_key": True,
    },
    {
        "preset_id": "dashscope",
        "label": "阿里云百炼 DashScope（通义千问）",
        "provider_type": "openai_compat",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-plus",
        "models": ["qwen-plus", "qwen-max", "qwen-turbo"],
        "is_cloud": True,
        "requires_api_key": True,
    },
    {
        "preset_id": "minimax",
        "label": "MiniMax OpenAI 兼容 API",
        "provider_type": "minimax",
        "base_url": "https://api.minimaxi.com/v1",
        "default_model": "MiniMax-M4",
        "models": ["MiniMax-M4", "MiniMax-M2.5-highspeed"],
        "is_cloud": True,
        "requires_api_key": True,
    },
    {
        "preset_id": "openai",
        "label": "OpenAI / 通用 OpenAI 兼容网关",
        "provider_type": "openai_compat",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4.1-mini",
        "models": ["gpt-4.1-mini", "gpt-4.1"],
        "is_cloud": True,
        "requires_api_key": True,
    },
    {
        "preset_id": "gemini",
        "label": "Google Gemini API",
        "provider_type": "gemini",
        "base_url": "https://generativelanguage.googleapis.com",
        "default_model": "gemini-2.5-flash",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro"],
        "is_cloud": True,
        "requires_api_key": True,
    },
]


def mask_api_key(raw_key: str) -> str:
    """将 API Key 脱敏为展示摘要（例如 sk-••••9f2a），严禁落日志或回传明文。"""
    clean = (raw_key or "").strip()
    if not clean:
        return ""
    if len(clean) <= 8:
        return "•" * len(clean)
    return f"{clean[:4]}••••{clean[-4:]}"


def provider_secret_aad(tenant_id: str, provider_id: str) -> str:
    """为每条租户供应商记录构造唯一 AES-GCM AAD，防跨租户/跨行密文替换攻击。"""
    return f"boardops-llm-provider:{tenant_id}:{provider_id}"


def validate_provider_url_syntax(
    base_url: str,
    *,
    provider_type: str,
    is_cloud: bool,
    allowed_private_hosts: set[str] | None = None,
) -> tuple[bool, str, str]:
    """同步校验供应商 Base URL 协议、主机与显式元数据/私网字面量拦截（无网络时也可严格校验）。"""
    raw = (base_url or "").strip().rstrip("/")
    if provider_type == "gemini" and not raw:
        return True, "ok", "https://generativelanguage.googleapis.com"
    if not raw:
        return False, "必须填写合法的 Base URL（http:// 或 https://）。", ""
    try:
        parsed = urlparse(raw)
    except Exception as exc:  # noqa: BLE001
        return False, f"非法 URL 格式：{exc}", ""
    if parsed.scheme not in ("http", "https"):
        return False, "Base URL 仅支持 http:// 或 https:// 协议。", ""
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, "Base URL 缺少主机名。", ""
    if parsed.username is not None or parsed.password is not None:
        return False, "Base URL 禁止内嵌 user:pass@ 凭据，请使用专用 API Key 字段。", ""
    if host in ("metadata.google.internal", "metadata") or is_metadata_or_link_local(host):
        return False, "安全拦截：禁止指向云厂商元数据或链路本地地址。", ""
    try:
        packed = socket.inet_aton(host)
        canonical_ipv4 = socket.inet_ntoa(packed)
        if is_metadata_or_link_local(canonical_ipv4):
            return False, f"安全拦截：禁止指向云元数据地址 {canonical_ipv4}。", ""
    except OSError:
        pass

    allow_priv = (not is_cloud) or (provider_type == "local")
    explicit_priv = bool(
        allowed_private_hosts
        and host in {h.strip().lower().rstrip(".") for h in allowed_private_hosts if h.strip()}
    )
    if not (allow_priv or explicit_priv):
        if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
            return False, "云端供应商禁止指向本机回环地址；若为本地 Ollama/vLLM，请选择「本地私有 (local)」类型。", ""
        try:
            ipaddress.ip_address(host.strip("[]"))
            restricted, reason = is_restricted_non_global(host)
            if restricted:
                return False, reason, ""
        except ValueError:
            pass
    return True, "ok", raw


def _parse_allowed_private_hosts(settings: Settings) -> set[str]:
    return {
        h.strip().lower().rstrip(".")
        for h in (settings.mcp_allow_private_hosts or "").split(",")
        if h.strip()
    }


class ModelProviderRegistry:
    """动态模型供应商管理服务：支持租户隔离 CRUD、AES-256-GCM 凭据加密与 DNS 钉扎实时连通性测试。"""

    def __init__(self, store: Any, settings: Settings | None = None) -> None:
        self.store = store
        self.settings = settings or get_settings()

    def _decrypt_api_key(self, row: dict[str, Any]) -> str:
        enc = str(row.get("encrypted_api_key") or "").strip()
        if not enc:
            return ""
        aad = provider_secret_aad(str(row.get("tenant_id") or "default"), str(row["provider_id"]))
        data = decrypt_secret_json(enc, self.settings.secret_encryption_key, aad=aad)
        return str(data.get("api_key") or "").strip()

    def list_providers(
        self,
        *,
        tenant_id: str = "default",
        enabled_only: bool = False,
    ) -> list[dict[str, Any]]:
        if not hasattr(self.store, "list_llm_providers"):
            return []
        return list(
            self.store.list_llm_providers(
                tenant_id=tenant_id,
                enabled_only=enabled_only,
                include_secret=False,
            )
        )

    def create_provider(
        self,
        *,
        tenant_id: str,
        name: str,
        provider_type: str,
        base_url: str = "",
        api_key: str = "",
        models: list[str] | None = None,
        default_model: str = "",
        is_default: bool = False,
        is_cloud: bool | None = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        ptype = provider_type.strip().lower()
        if ptype not in VALID_PROVIDER_TYPES:
            raise ValueError(f"不支持的模型供应商类型 '{provider_type}'。")
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("供应商名称不能为空。")
        eff_is_cloud = (ptype != "local") if is_cloud is None else bool(is_cloud)
        if ptype == "local":
            eff_is_cloud = False

        ok, reason, norm_url = validate_provider_url_syntax(
            base_url,
            provider_type=ptype,
            is_cloud=eff_is_cloud,
            allowed_private_hosts=_parse_allowed_private_hosts(self.settings),
        )
        if not ok:
            raise ValueError(reason)

        clean_models = [str(m).strip() for m in (models or []) if str(m).strip()]
        eff_default_model = default_model.strip() or (clean_models[0] if clean_models else "")
        if not eff_default_model:
            raise ValueError("请至少指定一个默认模型 ID（例如 qwen3:8b 或 deepseek-chat）。")
        if eff_default_model not in clean_models:
            clean_models.insert(0, eff_default_model)

        provider_id = f"prov_{uuid.uuid4().hex[:10]}"
        clean_key = (api_key or "").strip()
        encrypted = ""
        masked = ""
        if clean_key:
            encrypted = encrypt_secret_json(
                {"api_key": clean_key},
                self.settings.secret_encryption_key,
                aad=provider_secret_aad(tenant_id, provider_id),
            )
            masked = mask_api_key(clean_key)

        return self.store.upsert_llm_provider(
            provider_id=provider_id,
            tenant_id=tenant_id,
            name=clean_name,
            provider_type=ptype,
            base_url=norm_url,
            encrypted_api_key=encrypted,
            api_key_masked=masked,
            models=clean_models,
            default_model=eff_default_model,
            is_default=bool(is_default),
            is_cloud=eff_is_cloud,
            enabled=bool(enabled),
        )

    def update_provider(
        self,
        provider_id: str,
        *,
        tenant_id: str,
        name: str | None = None,
        provider_type: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        clear_api_key: bool = False,
        models: list[str] | None = None,
        default_model: str | None = None,
        is_default: bool | None = None,
        is_cloud: bool | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        existing = self.store.get_llm_provider(
            provider_id, tenant_id=tenant_id, include_secret=False
        )
        if existing is None:
            return None

        next_ptype = (provider_type or existing["provider_type"]).strip().lower()
        if next_ptype not in VALID_PROVIDER_TYPES:
            raise ValueError(f"不支持的模型供应商类型 '{next_ptype}'。")
        next_name = (name if name is not None else existing["name"]).strip()
        if not next_name:
            raise ValueError("供应商名称不能为空。")
        next_is_cloud = (
            False
            if next_ptype == "local"
            else (bool(is_cloud) if is_cloud is not None else bool(existing["is_cloud"]))
        )
        next_url_raw = base_url if base_url is not None else existing["base_url"]
        ok, reason, norm_url = validate_provider_url_syntax(
            next_url_raw,
            provider_type=next_ptype,
            is_cloud=next_is_cloud,
            allowed_private_hosts=_parse_allowed_private_hosts(self.settings),
        )
        if not ok:
            raise ValueError(reason)

        next_models = (
            [str(m).strip() for m in models if str(m).strip()]
            if models is not None
            else list(existing.get("models") or [])
        )
        next_default_model = (
            default_model.strip()
            if default_model is not None
            else str(existing.get("default_model") or "")
        )
        if not next_default_model and next_models:
            next_default_model = next_models[0]
        if not next_default_model:
            raise ValueError("默认模型 ID 不能为空。")
        if next_default_model not in next_models:
            next_models.insert(0, next_default_model)

        encrypted = ""
        masked = ""
        if api_key is not None and api_key.strip() and not clear_api_key:
            clean_key = api_key.strip()
            encrypted = encrypt_secret_json(
                {"api_key": clean_key},
                self.settings.secret_encryption_key,
                aad=provider_secret_aad(tenant_id, provider_id),
            )
            masked = mask_api_key(clean_key)

        return self.store.upsert_llm_provider(
            provider_id=provider_id,
            tenant_id=tenant_id,
            name=next_name,
            provider_type=next_ptype,
            base_url=norm_url,
            encrypted_api_key=encrypted,
            api_key_masked=masked,
            clear_api_key=clear_api_key,
            models=next_models,
            default_model=next_default_model,
            is_default=bool(existing["is_default"] if is_default is None else is_default),
            is_cloud=next_is_cloud,
            enabled=bool(existing["enabled"] if enabled is None else enabled),
        )

    def delete_provider(self, provider_id: str, *, tenant_id: str) -> bool:
        return bool(self.store.delete_llm_provider(provider_id, tenant_id=tenant_id))

    def resolve_runtime_provider(
        self,
        provider_type: str,
        model: str | None = None,
        *,
        tenant_id: str = "default",
    ) -> dict[str, Any] | None:
        """为 LLMGateway 解析匹配的已启用动态供应商（优先精确匹配模型 ID，其次租户默认供应商）。"""
        if not hasattr(self.store, "list_llm_providers"):
            return None
        rows = self.store.list_llm_providers(
            tenant_id=tenant_id,
            enabled_only=True,
            include_secret=True,
        )
        candidates = [r for r in rows if r.get("provider_type") == provider_type]
        if not candidates:
            return None

        target_model = (model or "").strip()
        chosen: dict[str, Any] | None = None
        if target_model:
            for row in candidates:
                row_models = set(row.get("models") or [])
                if target_model == row.get("default_model") or target_model in row_models:
                    chosen = row
                    break
        if chosen is None:
            chosen = next((r for r in candidates if r.get("is_default")), candidates[0])

        try:
            api_key = self._decrypt_api_key(chosen)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to decrypt API key for dynamic provider '%s': %s",
                chosen.get("provider_id"),
                exc,
            )
            return None

        return {
            **{k: v for k, v in chosen.items() if k != "encrypted_api_key"},
            "api_key": api_key,
        }

    def resolve_default_provider(self, *, tenant_id: str = "default") -> dict[str, Any] | None:
        """返回租户当前激活的默认动态供应商（不含明文密钥）。"""
        rows = self.list_providers(tenant_id=tenant_id, enabled_only=True)
        if not rows:
            return None
        return next((r for r in rows if r.get("is_default")), rows[0])

    def test_provider_connection(
        self,
        provider_id: str,
        *,
        tenant_id: str = "default",
        timeout_sec: float = 10.0,
    ) -> dict[str, Any]:
        """执行真实 DNS 钉扎连通性探测，探测可用模型并回写健康状态至数据库。"""
        row = self.store.get_llm_provider(provider_id, tenant_id=tenant_id, include_secret=True)
        if row is None:
            raise KeyError(f"LLM provider '{provider_id}' not found.")

        ptype = str(row["provider_type"])
        is_cloud = bool(row["is_cloud"])
        base_url = str(row.get("base_url") or "").strip().rstrip("/")
        if ptype == "gemini" and not base_url:
            base_url = "https://generativelanguage.googleapis.com"
        api_key = self._decrypt_api_key(row)

        allow_private = (not is_cloud) or (ptype == "local")
        probe_url = (
            f"{base_url}/v1beta/models"
            if ptype == "gemini"
            else f"{base_url}/models"
        )
        ok_dns, dns_reason, ips = validate_and_resolve_all_ips(
            probe_url,
            allow_private=allow_private,
            allowed_private_hosts=_parse_allowed_private_hosts(self.settings),
            require_https=False,
        )
        if not ok_dns or not ips:
            updated = self.store.update_llm_provider_health(
                provider_id,
                tenant_id=tenant_id,
                status="error",
                latency_ms=None,
                error=dns_reason,
            )
            return {
                "ok": False,
                "provider_id": provider_id,
                "status_code": 0,
                "latency_ms": 0.0,
                "discovered_models": [],
                "error": dns_reason,
                "provider": updated,
            }

        headers: dict[str, str] = {"Accept": "application/json"}
        if ptype == "gemini":
            if api_key:
                headers["x-goog-api-key"] = api_key
        elif api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        t0 = time.perf_counter()
        discovered: list[str] = []
        status_code = 0
        ok_conn = False
        err_msg = ""

        try:
            with build_pinned_httpx_client(
                probe_url,
                pinned_ip=ips,
                timeout=max(2.0, min(float(timeout_sec), 25.0)),
                follow_redirects=False,
            ) as client:
                resp = client.get(probe_url, headers=headers)
                status_code = resp.status_code
                if resp.status_code == 200:
                    ok_conn = True
                    try:
                        body = resp.json()
                        if isinstance(body, dict):
                            if isinstance(body.get("data"), list):
                                discovered = [
                                    str(it.get("id") or "")
                                    for it in body["data"]
                                    if isinstance(it, dict) and it.get("id")
                                ][:40]
                            elif isinstance(body.get("models"), list):
                                discovered = [
                                    str(it.get("name") or "").removeprefix("models/")
                                    for it in body["models"]
                                    if isinstance(it, dict) and it.get("name")
                                ][:40]
                    except ValueError:
                        pass
                elif ptype in ("openai_compat", "minimax") and resp.status_code in (404, 405):
                    # 部分 OpenAI 兼容供应商未实现 GET /models，改发 1-token chat/completions 最小探测
                    chat_url = f"{base_url}/chat/completions"
                    chat_resp = client.post(
                        chat_url,
                        headers={**headers, "Content-Type": "application/json"},
                        json={
                            "model": row.get("default_model") or "gpt-4.1-mini",
                            "messages": [{"role": "user", "content": "ping"}],
                            "max_tokens": 1,
                        },
                    )
                    status_code = chat_resp.status_code
                    if chat_resp.status_code == 200:
                        ok_conn = True
                    else:
                        err_msg = f"HTTP {chat_resp.status_code}: {chat_resp.text[:200]}"
                else:
                    err_msg = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:  # noqa: BLE001
            err_msg = f"连接探测失败 ({sanitize_url_for_log(probe_url)}): {exc}"

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        updated = self.store.update_llm_provider_health(
            provider_id,
            tenant_id=tenant_id,
            status="ok" if ok_conn else "error",
            latency_ms=latency_ms,
            error=err_msg,
        )
        return {
            "ok": ok_conn,
            "provider_id": provider_id,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "discovered_models": discovered,
            "error": err_msg,
            "provider": updated,
        }
