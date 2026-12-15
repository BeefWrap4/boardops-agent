"""共享网络安全与 DNS 钉扎传输层：彻底阻断 SSRF、DNS Rebinding TOCTOU、NAT64/6to4 与云元数据探测。"""

from __future__ import annotations

import ipaddress
import re
import socket
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

import httpcore
import httpx

METADATA_IPS = frozenset({"169.254.169.254", "100.100.100.200", "fd00:ec2::254"})
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_IPV6_6TO4 = ipaddress.ip_network("2002::/16")
_IPV6_TEREDO = ipaddress.ip_network("2001::/32")
_VALID_AUTHORITY_HOST_RE = re.compile(
    r"^(?:[A-Za-z0-9._-]+|\[[0-9a-fA-F:]+\])(?::\d+)?(?:/|\?|#|$)"
)
_PCT_TRIPLET_RE = re.compile(r"%[0-9A-Fa-f]{2}")


def _extract_embedded_ipv4_candidates(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> list[ipaddress.IPv4Address]:
    """提取 IPv4、IPv4-mapped、IPv4-compatible(::x)、SIIT(::ffff:0:x)、NAT64、6to4 与 Teredo 中可能嵌入的 IPv4 地址。"""
    if isinstance(ip_obj, ipaddress.IPv4Address):
        return [ip_obj]
    out: list[ipaddress.IPv4Address] = []
    if ip_obj.ipv4_mapped is not None:
        out.append(ip_obj.ipv4_mapped)
    if ip_obj.sixtofour is not None:
        out.append(ip_obj.sixtofour)
    if ip_obj.teredo is not None:
        out.extend([ip_obj.teredo[0], ip_obj.teredo[1]])
    val = int(ip_obj)
    # 兼容 ::a.b.c.d (高 96 位全 0) 与 SIIT ::ffff:0:a.b.c.d (0xFFFF0000) / ::ffff:0:0:a.b.c.d
    if (val >> 32) in (0, 0xFFFF0000, 0xFFFF00000000):
        low32 = val & 0xFFFFFFFF
        if low32 > 1:  # 排除 :: 与 ::1
            out.append(ipaddress.IPv4Address(low32))
    if ip_obj in _NAT64_WELL_KNOWN:
        out.append(ipaddress.IPv4Address(val & 0xFFFFFFFF))
    elif ip_obj in _NAT64_LOCAL:
        # RFC 6052 §2.2 / RFC 8215：精确覆盖 /32, /40, /48, /56, /64, /96（含字节 8 保留 u-octet 跳过布局）
        packed = ip_obj.packed
        out.extend(
            [
                ipaddress.IPv4Address(packed[12:16]),  # /96
                ipaddress.IPv4Address(packed[9:13]),  # /64
                ipaddress.IPv4Address(packed[7:8] + packed[9:12]),  # /56
                ipaddress.IPv4Address(packed[6:8] + packed[9:11]),  # /48
                ipaddress.IPv4Address(packed[5:8] + packed[9:10]),  # /40
                ipaddress.IPv4Address(packed[4:8]),  # /32
            ]
        )
    return out


def _extract_embedded_ipv4(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | None:
    cands = _extract_embedded_ipv4_candidates(ip_obj)
    return cands[0] if cands else None


def is_metadata_or_link_local(ip_str: str) -> bool:
    """判断 IP 是否指向云厂商元数据、链路本地或嵌入它们的 IPv6/NAT64/6to4/Teredo/SIIT 地址。"""
    clean = ip_str.strip().strip("[]").split("%", 1)[0]
    if clean in METADATA_IPS:
        return True
    try:
        ip_obj = ipaddress.ip_address(clean)
    except ValueError:
        return False
    for embedded in _extract_embedded_ipv4_candidates(ip_obj):
        if str(embedded) in METADATA_IPS or embedded.is_link_local:
            return True
    return str(ip_obj) in METADATA_IPS or ip_obj.is_link_local


def is_restricted_non_global(ip_str: str) -> tuple[bool, str]:
    """检测地址是否属于私网/回环/链路本地/CGNAT/NAT64/6to4/Teredo/保留/云元数据。"""
    clean = ip_str.strip().strip("[]").split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(clean)
    except ValueError:
        return True, f"非法 IP 地址 {ip_str}"
    if is_metadata_or_link_local(clean):
        return True, f"禁止访问云元数据或链路本地地址 {ip_obj}"
    if isinstance(ip_obj, ipaddress.IPv6Address) and (
        ip_obj in _NAT64_WELL_KNOWN
        or ip_obj in _NAT64_LOCAL
        or ip_obj in _IPV6_6TO4
        or ip_obj in _IPV6_TEREDO
    ):
        return True, f"SSRF 拦截：禁止访问 IPv6 过渡/NAT64 地址 {ip_obj}"
    embedded = _extract_embedded_ipv4(ip_obj)
    target = embedded if embedded is not None else ip_obj
    if (
        not target.is_global
        or target.is_multicast
        or target.is_private
        or target.is_loopback
        or target.is_link_local
        or target.is_reserved
        or target.is_unspecified
    ):
        return True, f"SSRF 拦截：目标主机解析到受限非公网地址 {ip_obj}"
    return False, "ok"


def validate_and_resolve_all_ips(
    url: str,
    *,
    allow_private: bool = False,
    allowed_private_hosts: set[str] | frozenset[str] | None = None,
    require_https: bool = False,
) -> tuple[bool, str, list[str]]:
    """一次 DNS 解析并完成 SSRF 全量校验，返回 `(ok, reason, ordered_ips)`（IPv4 优先，支持双栈容错 DNS 钉扎）。"""
    try:
        parsed = urlparse(url.strip())
    except Exception as exc:  # noqa: BLE001
        return False, f"非法 URL 格式：{exc}", []

    if require_https:
        if parsed.scheme != "https":
            return False, f"仅允许 https 协议，拒绝：{parsed.scheme}", []
    elif parsed.scheme not in ("http", "https"):
        return False, f"仅允许 http/https 协议，拒绝：{parsed.scheme}", []

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, "URL 缺少主机名", []
    if host in ("metadata.google.internal", "metadata") or is_metadata_or_link_local(host):
        return False, "禁止访问云厂商元数据服务", []

    # 规范化非常规数字/十六进制 IPv4 字面量，防 allow_private 绕过云元数据阻断
    try:
        packed = socket.inet_aton(host)
        canonical_ipv4 = socket.inet_ntoa(packed)
        if is_metadata_or_link_local(canonical_ipv4):
            return False, f"禁止访问云元数据或链路本地地址 {canonical_ipv4}", []
    except OSError:
        pass

    explicitly_allowed = bool(
        allowed_private_hosts
        and host in {h.strip().lower().rstrip(".") for h in allowed_private_hosts if h.strip()}
    )
    if not (allow_private or explicitly_allowed) and host in (
        "localhost",
        "127.0.0.1",
        "::1",
        "0.0.0.0",
    ):
        return False, "公网/受限模式下禁止访问本机回环地址", []

    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        return False, f"非法 URL 端口：{exc}", []
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        return False, f"域名解析失败：{exc}", []

    if not infos:
        return False, "域名未返回任何可用 IP 记录", []

    ipv4_ips: list[str] = []
    ipv6_ips: list[str] = []
    for info in infos:
        ip_str = str(info[4][0])
        if is_metadata_or_link_local(ip_str):
            return False, f"禁止访问云元数据或链路本地地址 {ip_str}", []
        if not (allow_private or explicitly_allowed):
            restricted, reason = is_restricted_non_global(ip_str)
            if restricted:
                return False, reason, []
        if ":" in ip_str:
            if ip_str not in ipv6_ips:
                ipv6_ips.append(ip_str)
        elif ip_str not in ipv4_ips:
            ipv4_ips.append(ip_str)

    ordered_ips = ipv4_ips + ipv6_ips
    return True, "ok", ordered_ips


def validate_and_resolve_url(
    url: str,
    *,
    allow_private: bool = False,
    allowed_private_hosts: set[str] | frozenset[str] | None = None,
    require_https: bool = False,
) -> tuple[bool, str, str | None]:
    """一次 DNS 解析并完成 SSRF 全量校验，返回 `(ok, reason, pinned_ip)`。"""
    ok, reason, ips = validate_and_resolve_all_ips(
        url,
        allow_private=allow_private,
        allowed_private_hosts=allowed_private_hosts,
        require_https=require_https,
    )
    if not ok:
        return False, reason, None
    return True, reason, (ips[0] if ips else None)


def sanitize_url_for_log(url: str) -> str:
    """脱敏日志/OTel 链路中的 URL：剔除 user:pass@ 凭据与 query 字符串。"""
    try:
        p = urlparse(url.strip())
        host = p.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{p.port}" if p.port else host
        return urlunparse((p.scheme, netloc, p.path or "/", "", "", ""))
    except Exception:  # noqa: BLE001
        return "<invalid-url>"


def _canonicalize_host_idna(host: str) -> str:
    clean = host.strip().lower().rstrip(".")
    if not clean:
        return clean
    try:
        return clean.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return clean


class _PinnedDNSBackend(httpcore.SyncBackend):
    """自定义 httpcore 同步网络后端：强制 TCP 直连已校验 IP（支持双栈多 IP 容错与 IDN），完整保留 Host 与 TLS SNI。"""

    def __init__(self, expected_host: str, pinned_ips: str | list[str]) -> None:
        super().__init__()
        self._expected_host = _canonicalize_host_idna(expected_host)
        self._pinned_ips = [pinned_ips] if isinstance(pinned_ips, str) else list(pinned_ips)

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        clean = _canonicalize_host_idna(host)
        if clean != self._expected_host:
            raise ValueError(
                f"DNS-pinned transport rejected unexpected host '{host}' (expected '{self._expected_host}')"
            )
        last_exc: Exception | None = None
        for ip in self._pinned_ips:
            try:
                return super().connect_tcp(
                    ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        assert last_exc is not None
        raise last_exc


def build_pinned_httpx_client(
    url: str,
    *,
    pinned_ip: str | list[str] | None,
    timeout: float = 15.0,
    follow_redirects: bool = False,
) -> httpx.Client:
    """构建 DNS 钉扎的同步 httpx.Client（始终 trust_env=False 禁用代理环境变量旁路）；无法注入钉扎层时 Fail-Closed。"""
    if not pinned_ip or (isinstance(pinned_ip, list) and not [x for x in pinned_ip if x]):
        raise ValueError("Refusing to build unpinned HTTP client without validated pinned_ip")
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    transport = httpx.HTTPTransport()
    if not (hasattr(transport, "_pool") and hasattr(transport._pool, "_network_backend")):
        raise RuntimeError(
            "httpcore transport network backend hook unavailable; refusing unpinned connection"
        )
    transport._pool._network_backend = _PinnedDNSBackend(host, pinned_ip)
    return httpx.Client(
        timeout=timeout, follow_redirects=follow_redirects, transport=transport, trust_env=False
    )


def _encode_userinfo_password(pwd: str) -> str:
    """保留已有合法 %XX 编码，同时对孤立 % 及 #/?/@/空格执行安全百分号编码。"""
    parts: list[str] = []
    pos = 0
    for m in _PCT_TRIPLET_RE.finditer(pwd):
        if m.start() > pos:
            parts.append(quote(pwd[pos : m.start()], safe="-_.~!$&'()*+,;="))
        parts.append(m.group(0))
        pos = m.end()
    if pos < len(pwd):
        parts.append(quote(pwd[pos:], safe="-_.~!$&'()*+,;="))
    return "".join(parts)


_AUTHORITY_PATH_RE = re.compile(
    r"^(?:\[[0-9a-fA-F:]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)(?::\d{1,5})?(?:/[^?#]*)?$"
)


def normalize_uri_password(url: str) -> str:
    """精准定位 authority 段的 user:pass@host，仅对凭据口令中未转义的特殊字符（#/?/@/%/空格）做百分号编码，不误伤路径/查询串中的 @。"""
    clean = url.strip()
    if "://" not in clean or "@" not in clean:
        return clean
    scheme, rest = clean.split("://", 1)

    # 先从右向左剥离合法的 ?query 尾段（前提是其左侧仍存在合法的 @host[:port][/path]），彻底避免把 ?application_name=ops@prod 误判为 authority
    head = rest
    query_tail = ""
    q_search = len(rest)
    while True:
        q_idx = rest.rfind("?", 0, q_search)
        if q_idx == -1:
            break
        cand_head = rest[:q_idx]
        cand_at = cand_head.rfind("@")
        if cand_at > 0 and _AUTHORITY_PATH_RE.match(cand_head[cand_at + 1 :]):
            head = cand_head
            query_tail = rest[q_idx:]
            break
        q_search = q_idx

    at_idx = -1
    search_end = len(head)
    while True:
        idx = head.rfind("@", 0, search_end)
        if idx == -1:
            break
        rhs = head[idx + 1 :]
        if _VALID_AUTHORITY_HOST_RE.match(rhs):
            at_idx = idx
            break
        search_end = idx
    if at_idx <= 0:
        return clean
    userinfo = head[:at_idx]
    host_and_path = head[at_idx + 1 :]
    if ":" not in userinfo:
        return clean
    user, pwd = userinfo.split(":", 1)
    encoded_pwd = _encode_userinfo_password(pwd)
    if encoded_pwd != pwd:
        return f"{scheme}://{user}:{encoded_pwd}@{host_and_path}{query_tail}"
    return clean
