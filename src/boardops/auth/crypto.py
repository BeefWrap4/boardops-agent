"""零重依赖密码哈希（PBKDF2-HMAC-SHA256）、HS256 JWT、API Key 与外部凭据信封加密。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

_PBKDF2_ITERS = 120_000


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def hash_password(password: str, *, salt_hex: str | None = None) -> str:
    """使用独立 16B 随机盐 + PBKDF2-HMAC-SHA256 生成不可逆密码哈希。"""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERS)
    return f"pbkdf2_sha256${_PBKDF2_ITERS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """恒定时间校验密码与 PBKDF2 哈希。"""
    try:
        algo, iters_s, salt_hex, expected_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iters_s),
        )
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:  # noqa: BLE001
        return False


def encode_jwt(payload: dict[str, Any], secret: str, *, expire_hours: int = 24) -> str:
    """签发标准 HS256 JWT（自带 iat/exp 声明）。"""
    now = int(time.time())
    body = {
        **payload,
        "iat": now,
        "exp": now + max(1, int(expire_hours)) * 3600,
    }
    header_b64 = _b64u_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64u_encode(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64u_encode(sig)}"


def decode_jwt(token: str, secret: str) -> dict[str, Any] | None:
    """验签并解码 HS256 JWT；签名无效或过期返回 None。"""
    try:
        parts = token.strip().split(".")
        if len(parts) != 3:
            return None
        header_b64, payload_b64, sig_b64 = parts
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
        actual_sig = _b64u_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        payload = json.loads(_b64u_decode(payload_b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        exp = int(payload.get("exp", 0))
        if exp <= int(time.time()):
            return None
        return payload
    except Exception:  # noqa: BLE001
        return None


def generate_api_key() -> tuple[str, str, str]:
    """生成带前缀的 Scoped API Key，返回 (plaintext, key_prefix, sha256_hash)。"""
    raw_secret = secrets.token_urlsafe(24)
    prefix = f"bops_live_{raw_secret[:6]}"
    plaintext = f"bops_live_{raw_secret}"
    key_hash = hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
    return plaintext, prefix, key_hash


def hash_api_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.strip().encode("utf-8")).hexdigest()


def encrypt_secret_json(data: dict[str, Any], master_key: str) -> str:
    """使用 AES-256-GCM（优先 cryptography）或认证流加密对外部 MCP 凭据信封加密。"""
    plaintext = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    key_bytes = hashlib.sha256(master_key.encode("utf-8")).digest()
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = secrets.token_bytes(12)
        ct = AESGCM(key_bytes).encrypt(nonce, plaintext, b"boardops-mcp-secret-v4")
        return "aesgcm$" + _b64u_encode(nonce) + "$" + _b64u_encode(ct)
    except Exception:  # noqa: BLE001
        nonce = secrets.token_bytes(16)
        stream = bytearray()
        counter = 0
        while len(stream) < len(plaintext):
            block = hashlib.sha256(key_bytes + nonce + counter.to_bytes(4, "big")).digest()
            stream.extend(block)
            counter += 1
        ct = bytes(a ^ b for a, b in zip(plaintext, stream[: len(plaintext)], strict=False))
        tag = hmac.new(key_bytes, nonce + ct, hashlib.sha256).digest()
        return "hmacctr$" + _b64u_encode(nonce) + "$" + _b64u_encode(ct) + "$" + _b64u_encode(tag)


def decrypt_secret_json(token: str, master_key: str) -> dict[str, Any]:
    """解密外部 MCP 凭据信封；空值返回空字典，密文损坏抛出 ValueError。"""
    if not token or not token.strip():
        return {}
    key_bytes = hashlib.sha256(master_key.encode("utf-8")).digest()
    parts = token.strip().split("$")
    if parts[0] == "aesgcm" and len(parts) == 3:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = _b64u_decode(parts[1])
        ct = _b64u_decode(parts[2])
        raw = AESGCM(key_bytes).decrypt(nonce, ct, b"boardops-mcp-secret-v4")
        return dict(json.loads(raw.decode("utf-8")))
    if parts[0] == "hmacctr" and len(parts) == 4:
        nonce = _b64u_decode(parts[1])
        ct = _b64u_decode(parts[2])
        tag = _b64u_decode(parts[3])
        expected = hmac.new(key_bytes, nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, tag):
            raise ValueError("Secret envelope authentication tag mismatch")
        stream = bytearray()
        counter = 0
        while len(stream) < len(ct):
            block = hashlib.sha256(key_bytes + nonce + counter.to_bytes(4, "big")).digest()
            stream.extend(block)
            counter += 1
        raw = bytes(a ^ b for a, b in zip(ct, stream[: len(ct)], strict=False))
        return dict(json.loads(raw.decode("utf-8")))
    raise ValueError("Unsupported encrypted secret envelope format")
