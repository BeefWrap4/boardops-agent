"""零重依赖密码哈希（PBKDF2-HMAC-SHA256）、HS256 JWT、API Key 与外部凭据信封加密。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

_PBKDF2_ITERS = 600_000
_JWT_ISSUER = "boardops-agent"
_JWT_AUDIENCE = "boardops-api"


def _hkdf_sha256(
    ikm: bytes, *, info: bytes, salt: bytes = b"boardops-hkdf-v4", length: int = 32
) -> bytes:
    """RFC 5869 HKDF-SHA256 密钥派生（零第三方依赖），实现加密键与认证键域分离。"""
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    okm = bytearray()
    t = b""
    counter = 1
    while len(okm) < length:
        t = hmac.new(prk, t + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(t)
        counter += 1
    return bytes(okm[:length])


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


def encode_jwt(
    payload: dict[str, Any],
    secret: str,
    *,
    expire_hours: int = 24,
    issuer: str = _JWT_ISSUER,
    audience: str = _JWT_AUDIENCE,
) -> str:
    """签发标准 HS256 JWT（自带 iat/exp/jti/iss/aud 声明）。"""
    now = int(time.time())
    body = {
        **payload,
        "iat": now,
        "exp": now + max(1, int(expire_hours)) * 3600,
        "jti": secrets.token_hex(16),
        "iss": issuer,
        "aud": audience,
    }
    header_b64 = _b64u_encode(
        json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8")
    )
    payload_b64 = _b64u_encode(
        json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64u_encode(sig)}"


def decode_jwt(
    token: str,
    secret: str,
    *,
    expected_issuer: str = _JWT_ISSUER,
    expected_audience: str = _JWT_AUDIENCE,
) -> dict[str, Any] | None:
    """验签并解码 HS256 JWT；强制校验 alg=HS256、签名、过期时间及 iss/aud 声明。"""
    try:
        parts = token.strip().split(".")
        if len(parts) != 3:
            return None
        header_b64, payload_b64, sig_b64 = parts
        header = json.loads(_b64u_decode(header_b64).decode("utf-8"))
        if not isinstance(header, dict) or header.get("alg") != "HS256":
            return None
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
        actual_sig = _b64u_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        payload = json.loads(_b64u_decode(payload_b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        exp = int(payload.get("exp", 0))
        now_ts = int(time.time())
        if exp <= now_ts:
            return None
        if "nbf" in payload and int(payload["nbf"]) > now_ts:
            return None
        if payload.get("iss") != expected_issuer:
            return None
        if payload.get("aud") != expected_audience:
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


def encrypt_secret_json(
    data: dict[str, Any],
    master_key: str,
    *,
    aad: str = "boardops-mcp-secret-v4",
) -> str:
    """使用 HKDF-SHA256 + AES-256-GCM 对外部 MCP 凭据信封加密，绑定上下文 AAD 防密文跨行替换。"""
    plaintext = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    aad_bytes = aad.encode("utf-8")
    ikm = master_key.encode("utf-8")
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        enc_key = _hkdf_sha256(ikm, info=b"boardops-secret-ctr-enc-v4", length=32)
        mac_key = _hkdf_sha256(ikm, info=b"boardops-secret-ctr-mac-v4", length=32)
        nonce = secrets.token_bytes(16)
        stream = bytearray()
        counter = 0
        while len(stream) < len(plaintext):
            block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
            stream.extend(block)
            counter += 1
        ct = bytes(a ^ b for a, b in zip(plaintext, stream[: len(plaintext)], strict=False))
        aad_framed = len(aad_bytes).to_bytes(4, "big") + aad_bytes
        tag = hmac.new(mac_key, aad_framed + nonce + ct, hashlib.sha256).digest()
        return "hmacctr2$" + _b64u_encode(nonce) + "$" + _b64u_encode(ct) + "$" + _b64u_encode(tag)

    aes_key = _hkdf_sha256(ikm, info=b"boardops-secret-aesgcm-v4", length=32)
    nonce = secrets.token_bytes(12)
    ct = AESGCM(aes_key).encrypt(nonce, plaintext, aad_bytes)
    return "aesgcm2$" + _b64u_encode(nonce) + "$" + _b64u_encode(ct)


def decrypt_secret_json(
    token: str,
    master_key: str,
    *,
    aad: str = "boardops-mcp-secret-v4",
    allow_legacy: bool = False,
) -> dict[str, Any]:
    """解密外部 MCP 凭据信封（默认仅接受 v4.2+ HKDF+上下文 AAD 新密文，防止无 AAD 旧格式降级）。"""
    if not token or not token.strip():
        return {}
    ikm = master_key.encode("utf-8")
    aad_bytes = aad.encode("utf-8")
    parts = token.strip().split("$")
    if parts[0] == "aesgcm2" and len(parts) == 3:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        aes_key = _hkdf_sha256(ikm, info=b"boardops-secret-aesgcm-v4", length=32)
        nonce = _b64u_decode(parts[1])
        ct = _b64u_decode(parts[2])
        raw = AESGCM(aes_key).decrypt(nonce, ct, aad_bytes)
        return dict(json.loads(raw.decode("utf-8")))
    if parts[0] == "hmacctr2" and len(parts) == 4:
        enc_key = _hkdf_sha256(ikm, info=b"boardops-secret-ctr-enc-v4", length=32)
        mac_key = _hkdf_sha256(ikm, info=b"boardops-secret-ctr-mac-v4", length=32)
        nonce = _b64u_decode(parts[1])
        ct = _b64u_decode(parts[2])
        tag = _b64u_decode(parts[3])
        aad_framed = len(aad_bytes).to_bytes(4, "big") + aad_bytes
        expected = hmac.new(mac_key, aad_framed + nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, tag):
            legacy_expected = hmac.new(
                mac_key, aad_bytes + b"|" + nonce + ct, hashlib.sha256
            ).digest()
            if not (allow_legacy and hmac.compare_digest(legacy_expected, tag)):
                raise ValueError("Secret envelope authentication tag mismatch")
        stream = bytearray()
        counter = 0
        while len(stream) < len(ct):
            block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
            stream.extend(block)
            counter += 1
        raw = bytes(a ^ b for a, b in zip(ct, stream[: len(ct)], strict=False))
        return dict(json.loads(raw.decode("utf-8")))
    if not allow_legacy:
        raise ValueError("Unsupported or deprecated encrypted secret envelope format")
    # 仅在显式数据迁移场景允许读取历史 v4.0 无上下文 AAD 密文格式
    legacy_key = hashlib.sha256(ikm).digest()
    if parts[0] == "aesgcm" and len(parts) == 3:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = _b64u_decode(parts[1])
        ct = _b64u_decode(parts[2])
        raw = AESGCM(legacy_key).decrypt(nonce, ct, b"boardops-mcp-secret-v4")
        return dict(json.loads(raw.decode("utf-8")))
    if parts[0] == "hmacctr" and len(parts) == 4:
        nonce = _b64u_decode(parts[1])
        ct = _b64u_decode(parts[2])
        tag = _b64u_decode(parts[3])
        expected = hmac.new(legacy_key, nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, tag):
            raise ValueError("Secret envelope authentication tag mismatch")
        stream = bytearray()
        counter = 0
        while len(stream) < len(ct):
            block = hashlib.sha256(legacy_key + nonce + counter.to_bytes(4, "big")).digest()
            stream.extend(block)
            counter += 1
        raw = bytes(a ^ b for a, b in zip(ct, stream[: len(ct)], strict=False))
        return dict(json.loads(raw.decode("utf-8")))
    raise ValueError("Unsupported encrypted secret envelope format")
