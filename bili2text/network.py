"""公网请求边界：固定已验证地址，保留原 Host、TLS SNI 和证书校验。"""
from __future__ import annotations

from contextlib import contextmanager
import http.client
import ipaddress
import queue
import re
import socket
import threading
import time
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter

from .governance import BLOCK_BODY_LIMIT, blocked_api_login

_DNS = socket.getaddrinfo
_DNS_SLOTS = threading.BoundedSemaphore(4)
_CONTROL = re.compile(r"[\x00-\x20\x7f\\]|%(?:0[0-9a-f]|1[0-9a-f]|7f)", re.I)


class NetworkError(ValueError):
    """对外只返回固定原因，不包含原始 URL、Cookie 或代理密码。"""


def _url_parts(url: str, allowed_hosts=None, *, allowed_ports=(443,)):
    if not isinstance(url, str) or not url or len(url) > 8192 or _CONTROL.search(url):
        raise NetworkError("链接为空、过长或含控制字符")
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if (parsed.scheme != "https" or not host or (parsed.port or 443) not in allowed_ports
                or parsed.port == 0
                or parsed.username is not None or parsed.password is not None
                or "%" in host or host.endswith(".")):
            raise ValueError
        host.encode("idna")
    except (ValueError, UnicodeError):
        raise NetworkError("链接必须是无账号密码、使用允许端口的 HTTPS 地址") from None
    if allowed_hosts is not None and host not in allowed_hosts:
        raise NetworkError("链接域名不在允许的平台范围内")
    return parsed


def _resolve(host, port, family=0, type=socket.SOCK_STREAM, proto=0, flags=0):
    # DNS 没有标准库超时参数；最多四个守护查询，超时后不阻塞请求或进程退出。
    deadline = time.monotonic() + 5
    if not _DNS_SLOTS.acquire(timeout=5):
        raise NetworkError("DNS 查询繁忙，请稍后重试")
    result = queue.Queue(maxsize=1)

    def lookup():
        try:
            result.put(_DNS(host, port, family, type, proto, flags))
        except (OSError, UnicodeError, ValueError):
            result.put(None)
        finally:
            _DNS_SLOTS.release()

    threading.Thread(target=lookup, daemon=True).start()
    try:
        addresses = result.get(timeout=max(0, deadline - time.monotonic()))
    except queue.Empty:
        raise NetworkError("DNS 解析超时") from None
    if not addresses:
        raise NetworkError("无法解析平台地址")
    return addresses


def _check_addresses(addresses):
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address[4][0])
        except ValueError:
            raise NetworkError("平台地址无效") from None
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise NetworkError("拒绝访问内网、回环或其他非公网地址")
    return addresses


def validate_public_url(url: str, allowed_hosts=None, *, allowed_ports=(443,)) -> str:
    parsed = _url_parts(url, allowed_hosts, allowed_ports=allowed_ports)
    _check_addresses(_resolve(parsed.hostname, parsed.port or 443))
    return url


def _proxy_parts(proxy):
    if not proxy:
        return None
    try:
        if not isinstance(proxy, str) or len(proxy) > 8192:
            raise ValueError
        parts = urlsplit(proxy)
        port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
        if (_CONTROL.search(proxy) or parts.scheme not in ("http", "https") or not parts.hostname
                or parts.path not in ("", "/") or parts.query or parts.fragment
                or not 1 <= port <= 65535):
            raise ValueError
        return parts
    except (TypeError, ValueError):
        raise NetworkError("代理必须是有效的 HTTP 或 HTTPS 代理地址") from None


class _PublicAdapter(HTTPAdapter):
    def __init__(self, allowed_hosts=None, governor=None, before_send=None, defer_diagnostics=False):
        self.allowed_hosts = allowed_hosts
        self.governor = governor
        self.before_send = before_send
        self.defer_diagnostics = defer_diagnostics
        super().__init__(max_retries=0)

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host, options = super().build_connection_pool_key_attributes(request, verify, cert)
        options.update(assert_hostname=request._public_host, server_hostname=request._public_host)
        return host, options

    def send(self, request, **kwargs):
        if kwargs.get("verify") is False:
            raise NetworkError("公网请求不能关闭 TLS 证书校验")
        parsed = _url_parts(request.url, self.allowed_hosts)
        addresses = _check_addresses(_resolve(parsed.hostname, 443))
        started = self.governor.before_request(request.url) if self.governor else None
        if self.before_send:
            self.before_send(request)
            parsed = _url_parts(request.url, self.allowed_hosts)
        ip = addresses[0][4][0]
        pinned = request.copy()
        pinned._public_host = parsed.hostname
        pinned.url = urlunsplit(("https", f"[{ip}]" if ":" in ip else ip,
                                parsed.path, parsed.query, parsed.fragment))
        pinned.headers["Host"] = parsed.hostname
        try:
            response = super().send(pinned, **kwargs)
        except requests.Timeout:
            if self.governor:
                self.governor.observe(request.url, status=408, started=started, attempt=getattr(self.governor, "attempt", 1))
            raise
        except requests.exceptions.ProxyError:
            if self.governor:
                self.governor.observe(request.url, status=407, started=started, attempt=getattr(self.governor, "attempt", 1))
            raise
        except requests.RequestException:
            if self.governor:
                self.governor.observe(request.url, failure_category="network", started=started, attempt=getattr(self.governor, "attempt", 1))
            raise
        response.url, response.request = request.url, request
        response._governor_started = started
        if self.governor:
            try:
                business_code = None
                login_ok = None
                if (response.status_code == 412 and parsed.hostname == "api.bilibili.com"
                        and "json" in response.headers.get("Content-Type", "").lower()):
                    # 412 一定暂停；仅读取当前响应中的小型错误正文，不再发请求验证登录。
                    try:
                        payload = bytearray()
                        for chunk in response.iter_content(8192):
                            payload.extend(chunk)
                            if len(payload) > BLOCK_BODY_LIMIT:
                                break
                        business_code, login_ok = blocked_api_login(payload, nav=parsed.path == "/x/web-interface/nav")
                    except (OSError, requests.RequestException):
                        pass
                self.governor.observe(request.url, status=response.status_code, business_code=business_code, login_ok=login_ok,
                                      retry_after=response.headers.get("Retry-After"), started=started,
                                      attempt=getattr(self.governor, "attempt", 1),
                                      diagnostic=not self.defer_diagnostics or response.is_redirect)
            except BaseException:
                response.close()
                raise
        return response


class _PublicSession(requests.Session):
    def request(self, method, url, **kwargs):
        _url_parts(url)
        kwargs.setdefault("timeout", 15)
        return super().request(method, url, **kwargs)

    def send(self, request, **kwargs):
        try:
            return super().send(request, **kwargs)
        except requests.Timeout:
            raise requests.Timeout("公网请求超时，请检查网络或代理") from None
        except requests.exceptions.ProxyError:
            raise requests.exceptions.ProxyError("代理连接或认证失败") from None
        except requests.RequestException:
            raise NetworkError("公网请求失败，请检查网络、代理或 TLS 证书") from None


def public_session(proxy: str = "", allowed_hosts=None, *, governor=None, before_send=None, defer_diagnostics=False) -> requests.Session:
    _proxy_parts(proxy)
    session = _PublicSession()
    session.trust_env = False
    session.max_redirects = 5
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    adapter = _PublicAdapter(allowed_hosts, governor=governor, before_send=before_send, defer_diagnostics=defer_diagnostics)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


@contextmanager
def guard_socket_connections(proxy: str = ""):
    """仅在独立下载进程内使用，保护 urllib 实际连接和代理 CONNECT 的目标。"""
    proxy_parts = _proxy_parts(proxy)
    endpoint = (proxy_parts.hostname, proxy_parts.port or (443 if proxy_parts.scheme == "https" else 80)) if proxy_parts else None
    original_dns, original_tunnel = socket.getaddrinfo, http.client.HTTPConnection._tunnel

    def checked_dns(host, port, family=0, type=0, proto=0, flags=0):
        addresses = _resolve(host, port, family, type, proto, flags)
        if endpoint and (host, int(port)) == endpoint:
            return addresses
        return _check_addresses(addresses)

    def pinned_tunnel(connection):
        host = connection._tunnel_host
        addresses = _check_addresses(_resolve(host, connection._tunnel_port))
        connection._tunnel_host = addresses[0][4][0]
        headers = connection._tunnel_headers
        ip = connection._tunnel_host
        connection._tunnel_headers = {k: v for k, v in headers.items() if k.lower() != "host"}
        connection._tunnel_headers["Host"] = f"[{ip}]:{connection._tunnel_port}" if ":" in ip else f"{ip}:{connection._tunnel_port}"
        try:
            return original_tunnel(connection)
        finally:
            connection._tunnel_host = host
            connection._tunnel_headers = headers

    socket.getaddrinfo, http.client.HTTPConnection._tunnel = checked_dns, pinned_tunnel
    try:
        yield
    finally:
        socket.getaddrinfo, http.client.HTTPConnection._tunnel = original_dns, original_tunnel
