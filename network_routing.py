"""在配置的目的地主机上直连，其他请求沿用环境或系统代理。"""
import ipaddress
import socket
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit
from urllib import request as urllib_request
from urllib.request import HTTPRedirectHandler, OpenerDirector, ProxyHandler, Request, build_opener

DIRECT_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
POSSIBLE_TUN_RANGES = (ipaddress.ip_network("198.18.0.0/15"), ipaddress.ip_network("fc00::/7"))
_direct_hosts = DIRECT_HOSTS


def configure_direct_hosts(hosts: Iterable[str]) -> frozenset[str]:
    global _direct_hosts
    if isinstance(hosts, (str, bytes)):
        raise ValueError("network.direct_hosts 必须为主机名列表。")
    values = tuple(hosts)
    if any(not isinstance(host, str) for host in values):
        raise ValueError("network.direct_hosts 必须为主机名列表。")
    _direct_hosts = DIRECT_HOSTS | frozenset(host.strip().lower().rstrip(".") for host in values if host.strip())
    return _direct_hosts


def direct_host_uses_virtual_dns(url: str) -> bool:
    parsed = urlsplit(url)
    if not parsed.hostname or not should_connect_directly(url):
        return False
    try:
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80),
                                       type=socket.SOCK_STREAM)
    except OSError:
        return False
    return any(ipaddress.ip_address(addr[0]) in network
               for *_, addr in addresses for network in POSSIBLE_TUN_RANGES)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Request, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> None:
        # 认证信息仅交给配置的请求目的地。
        return None


def should_connect_directly(url: str) -> bool:
    host = urlsplit(url).hostname
    return bool(host and host.rstrip(".").lower() in _direct_hosts)


def effective_proxies() -> dict[str, str]:
    """保留显式代理优先级，避免仅 NO_PROXY 遮蔽 Windows 系统代理。"""
    environment = urllib_request.getproxies_environment()
    if any(key != "no" for key in environment):
        return environment
    registry_reader = getattr(urllib_request, "getproxies_registry", None)
    system = registry_reader() if registry_reader is not None else urllib_request.getproxies()
    return {**system, **environment}


def build_request_opener(url: str) -> OpenerDirector:
    proxy = ProxyHandler({}) if should_connect_directly(url) else ProxyHandler(effective_proxies())
    return build_opener(proxy, NoRedirect())


def open_request(request: Request, timeout: float) -> Any:
    return build_request_opener(request.full_url).open(request, timeout=timeout)
