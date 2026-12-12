"""出站地址校验（SSRF 防护）。

用户可在「模型供应商」里填任意 ``baseUrl``，服务端会立刻向它发一次 POST 做连通性
测试。若不校验，任何已登录账号都能让服务器去打本机端口、内网服务或云元数据接口
（``169.254.169.254``），把响应回显当成「测试结果」。

本模块只做一件事：判断一个 URL 是否允许服务端主动访问。

规则：
- scheme 只允许 http / https；
- 主机名解析出的**每一个** IP 都必须落在公网；
- 拒绝环回、私网、链路本地、多播、保留、未指定地址，IPv4 与 IPv6 同标准；
- 拒绝对 ``localhost`` / ``*.local`` 等本地名字的直接放行（交给解析判定）。

已知边界：校验与实际连接之间存在 DNS 重绑定窗口（TOCTOU）。当前通过
「校验后仍不跟随重定向 + 不信任响应体」把可利用面压到最小；彻底消除需要把
解析结果固定到连接层（自定义 transport），留作后续增强。
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Callable, Iterable
from urllib.parse import urlsplit

ALLOWED_SCHEMES = frozenset({"http", "https"})

# 显式拒绝的网段（ipaddress 的 is_private/is_loopback 已覆盖大部分，这里再兜一层）
_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",     # 运营商级 NAT
        "127.0.0.0/8",
        "169.254.0.0/16",    # 链路本地 / 云元数据
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",       # 多播
        "240.0.0.0/4",       # 保留
        "::1/128",
        "fc00::/7",          # 唯一本地地址
        "fe80::/10",         # 链路本地
        "ff00::/8",          # 多播
    )
)


class OutboundURLRejected(ValueError):
    """目标地址不允许服务端访问。"""


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.is_private or ip.is_loopback or ip.is_link_local:
        return True
    if ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked_ip(ip.ipv4_mapped)
    return any(ip in net for net in _BLOCKED_NETWORKS)


def _default_resolver(host: str, port: int) -> Iterable[str]:
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    return [info[4][0] for info in infos]


def validate_outbound_url(
    url: str,
    *,
    resolver: Callable[[str, int], Iterable[str]] | None = None,
    allow_private: bool | None = None,
) -> str:
    """校验 URL 是否可被服务端主动访问；通过则原样返回，否则抛 OutboundURLRejected。

    ``allow_private`` 为真时跳过内网判定，仅供**完全自托管**部署显式开启
    （默认关闭；开启后 SSRF 防护失效，需自行保证网络层隔离）。
    """
    if allow_private is None:
        try:
            from bizatlas.config import get_settings

            allow_private = bool(get_settings().bizatlas_allow_private_outbound)
        except Exception:  # noqa: BLE001 - 配置不可用时按最严格处理
            allow_private = False
    raw = (url or "").strip()
    if not raw:
        raise OutboundURLRejected("URL 为空")

    parts = urlsplit(raw)
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise OutboundURLRejected(f"只允许 http/https，收到 {parts.scheme or '空'}")

    host = (parts.hostname or "").strip("[]")
    if not host:
        raise OutboundURLRejected("URL 缺少主机名")

    try:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError as exc:  # 端口越界（如 :99999）
        raise OutboundURLRejected(f"端口非法：{exc}") from exc

    # 字面量 IP：直接判定，不走 DNS
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not allow_private and _is_blocked_ip(literal):
            raise OutboundURLRejected(f"{host} 指向内网/保留地址，已拒绝")
        return raw

    if not allow_private and host.lower().rstrip(".") in {"localhost", "localhost.localdomain"}:
        raise OutboundURLRejected(f"{host} 是本地地址，已拒绝")

    if allow_private:
        return raw

    resolve = resolver or _default_resolver
    try:
        addrs = list(resolve(host, port))
    except OSError as exc:
        raise OutboundURLRejected(f"域名解析失败：{exc}") from exc
    if not addrs:
        raise OutboundURLRejected("域名未解析到任何地址")

    for addr in addrs:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as exc:
            raise OutboundURLRejected(f"解析结果非法：{addr}") from exc
        if _is_blocked_ip(ip):
            raise OutboundURLRejected(f"{host} 解析到内网/保留地址 {addr}，已拒绝")
    return raw


def redact_detail(text: str, limit: int = 120) -> str:
    """截断并清洗上游错误文本，避免把内网响应体原样回显给调用方。"""
    cleaned = " ".join((text or "").split())
    return cleaned[:limit]
