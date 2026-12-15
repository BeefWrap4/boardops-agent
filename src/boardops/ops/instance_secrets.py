"""零配置首启自动高熵密钥持久化管理（单机/单卷生产开箱即用，多副本仍支持显式 Secret Manager 注入）。"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from boardops.config import Settings

logger = logging.getLogger(__name__)

DEV_PLACEHOLDER_SECRETS: frozenset[str] = frozenset(
    {
        "boardops-v3-dev-hmac-secret",
        "boardops-v4-dev-jwt-secret-change-in-prod",
        "boardops-v4-dev-envelope-key-32b",
        "boardops-v3-hmac-prod-secret",
    }
)

_SECRET_FIELDS: tuple[str, ...] = (
    "jwt_secret",
    "secret_encryption_key",
    "mcp_approval_secret",
)
_FILE_LOCK = threading.Lock()


def is_weak_or_placeholder_secret(val: str | None) -> bool:
    """判断密钥是否为空、长度不足 32 位或仍为仓库公开默认占位值。"""
    clean = (val or "").strip()
    return len(clean) < 32 or clean in DEV_PLACEHOLDER_SECRETS


def resolve_instance_secrets_path(settings: Settings) -> Path:
    """解析实例持久化密钥文件路径：优先显式 INSTANCE_SECRETS_PATH，否则与数据卷同目录存放。"""
    if settings.instance_secrets_path is not None:
        return Path(settings.instance_secrets_path)
    return Path(settings.trace_db_path).parent / "instance_secrets.json"


def _set_owner_only_permissions(path: Path) -> None:
    """在 POSIX 系统上强制设置 0600 仅属主可读写权限（Windows 上静默忽略不支持的位）。"""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_existing_secrets(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        out: dict[str, str] = {}
        for key in _SECRET_FIELDS:
            val = raw.get(key)
            if isinstance(val, str) and not is_weak_or_placeholder_secret(val):
                out[key] = val.strip()
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to read existing instance secrets from %s: %s", path, exc)
        return {}


def ensure_instance_secrets(
    settings: Settings,
    *,
    path: Path | None = None,
) -> dict[str, Any]:
    """在服务冷启动时确保三项核心密钥为持久化高熵 CSPRNG 值。

    - 若三项密钥均已通过环境变量/Secret Manager 强配置，直接返回 source='env'，不落盘任何文件；
    - 若在 allow_dev_defaults 或 demo_mode 下，保留既有开发/演示行为；
    - 若未显式配置且允许自动生成，则原子加载或生成 36B urlsafe CSPRNG 密钥并持久化至 0600 文件，
      确保容器重启或重新启动后 JWT 与 AES-256-GCM 加密凭据 100% 连续可用。
    """
    if settings.allow_dev_defaults or settings.demo_mode:
        return {"source": "dev_or_demo", "generated": [], "path": None}

    weak_fields = [f for f in _SECRET_FIELDS if is_weak_or_placeholder_secret(getattr(settings, f, ""))]
    if not weak_fields:
        return {"source": "env", "generated": [], "path": None}

    if not settings.auto_generate_instance_secrets:
        return {"source": "disabled", "generated": [], "path": None}

    secrets_path = Path(path) if path is not None else resolve_instance_secrets_path(settings)
    with _FILE_LOCK:
        secrets_path.parent.mkdir(parents=True, exist_ok=True)
        existing = _read_existing_secrets(secrets_path)
        merged: dict[str, str] = {}
        generated: list[str] = []
        loaded_from_file = False

        for field in _SECRET_FIELDS:
            current = (getattr(settings, field, "") or "").strip()
            if not is_weak_or_placeholder_secret(current):
                merged[field] = current
            elif field in existing:
                merged[field] = existing[field]
                loaded_from_file = True
            else:
                merged[field] = secrets.token_urlsafe(36)
                generated.append(field)

        if generated:
            payload = {
                "schema_version": 1,
                "created_at": datetime.now(UTC).isoformat(),
                **{k: merged[k] for k in _SECRET_FIELDS},
            }
            tmp_path = secrets_path.with_name(f".{secrets_path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            try:
                fd = os.open(
                    str(tmp_path),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, indent=2)
                    fh.write("\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                _set_owner_only_permissions(tmp_path)
                # 若并发进程在写入期间已生成合法文件，则优先保留已落盘版本防多进程密钥分裂
                concurrent = _read_existing_secrets(secrets_path)
                if all(k in concurrent for k in _SECRET_FIELDS):
                    merged.update(concurrent)
                    generated = []
                    loaded_from_file = True
                else:
                    os.replace(tmp_path, secrets_path)
                    _set_owner_only_permissions(secrets_path)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

        for field in _SECRET_FIELDS:
            setattr(settings, field, merged[field])

        if generated:
            logger.info(
                "Auto-generated persistent CSPRNG instance secrets (%s) at %s (mode 0600).",
                ", ".join(generated),
                secrets_path,
            )
            if settings.pg_dsn.strip():
                logger.warning(
                    "PostgreSQL multi-replica mode detected with auto-generated secrets file %s; "
                    "inject explicit JWT_SECRET/SECRET_ENCRYPTION_KEY/MCP_APPROVAL_SECRET across replicas.",
                    secrets_path,
                )
        elif loaded_from_file:
            logger.info("Loaded persistent instance secrets from %s.", secrets_path)

        return {
            "source": "generated" if generated else "file",
            "generated": generated,
            "path": str(secrets_path),
        }
