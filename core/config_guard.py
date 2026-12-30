#!/usr/bin/env python3
"""浏览器访问的信任边界（本机绑定 / Host / Origin / 进程内令牌）。

为什么需要：
- 写配置 = 改磁盘上的密钥与接口地址，能力等同于改服务器凭据；而生成、上传等
  其它写接口同样有真实副作用（花钱、写盘）。
- 本项目只监听 127.0.0.1（见 main.py 的 uvicorn.run(host="127.0.0.1")），
  但"只监听本机"挡不住浏览器里别的网页对本机发请求（CSRF），也挡不住
  DNS rebinding（恶意域名解析到 127.0.0.1 后变成"同源"）。

因此：
- 对**全部 /api/*** 请求校验 Host（只认回环主机名）；
- 对非安全方法（POST/PUT/PATCH/DELETE）校验 Origin（必须是本机同源）与
  Sec-Fetch-Site（拒 cross-site）；
- `/api/config` 的写操作再叠加进程内随机令牌。

作用域限制：这套防护是为「单人本地工具」设计的。若要支持远程访问，
必须重新设计（TLS + 真实认证 + 速率限制），不能直接沿用。
"""

import os
import secrets
import sys
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse

# 进程内随机令牌：每次启动都变，不落盘、不进配置文件、不写环境变量。
# 不落盘是关键——落盘等于把钥匙挂在门上；进程内则即使被本机其他程序读到旧值，
# 下次启动即失效。
CONFIG_TOKEN = secrets.token_urlsafe(32)

# 需要写令牌的路径前缀。只有非安全方法才校验令牌（GET 首屏要加载）。
GUARDED_PREFIX = "/api/config"

# 允许的本机主机名（Host 头 / Origin 主机名）。IPv6 统一去括号成 "::1"。
_ALLOWED_ORIGIN_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# 非安全方法：需要过 Origin / Sec-Fetch-Site 校验。
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

TOKEN_HEADER = "X-Config-Token"


def _is_test_runtime() -> bool:
    """是否跑在 pytest 下（仅测试环境放行 Host=testserver / client=testclient）。"""
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


def _parse_authority(raw: str | None) -> tuple[str, int | None] | None:
    """解析 Host / authority → (小写 hostname, 显式端口或 None)；非法返回 None。"""
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            return None
        hostname = text[1:end].lower()
        rest = text[end + 1 :]
        if not rest:
            return hostname, None
        if not rest.startswith(":"):
            return None
        port_text = rest[1:]
    else:
        if text.count(":") == 0:
            return text.lower(), None
        if text.count(":") > 1:
            return None  # 未加方括号的 IPv6 / 多冒号均非法
        hostname, port_text = text.rsplit(":", 1)
        hostname = hostname.lower()
    if not hostname or not port_text.isdigit():
        return None
    port = int(port_text)
    if not 0 < port < 65536:
        return None
    return hostname, port


def _origin_parts(origin: str) -> tuple[str, str, int] | None:
    """解析 Origin → (scheme, 小写 hostname, 端口)；非本机 / 非法 / 带路径均 None。"""
    try:
        parts = urlsplit(origin)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return None
    hostname = (parts.hostname or "").lower()
    if hostname not in _ALLOWED_ORIGIN_HOSTS:
        return None
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return parts.scheme, hostname, port


def is_loopback(client_host: str | None) -> bool:
    """请求来源是否为本机。拿不到 client（测试直调路由时）按放行处理。"""
    if not client_host:
        return True
    return client_host in {"127.0.0.1", "::1", "localhost"} or (
        _is_test_runtime() and client_host in {"testclient", "testserver"}
    )


def host_allowed(request: Request) -> bool:
    """校验 Host 头：只允许本机回环主机名（测试环境额外允许 testserver）。

    DNS rebinding 会把恶意域名解析到 127.0.0.1，此时 client/Origin 都可能像本机，
    但 Host 头仍是攻击者域名——这是区分"真本机页面"与"重绑定页面"的锚点。
    """
    parsed = _parse_authority(request.headers.get("host"))
    if parsed is None:
        return False
    hostname, _port = parsed
    if hostname in _ALLOWED_ORIGIN_HOSTS:
        return True
    return hostname == "testserver" and _is_test_runtime()


def origin_allowed(request: Request) -> bool:
    """Origin 是否可信：缺省放行（非浏览器客户端），存在则必须是本机同源。

    "同源"= 主机名在白名单内 +（真实请求带 Host 头时）端口与 Host 一致。
    不能用字符串切冒号：`http://localhost:7860.evil.example` 这类畸形串会被误判。
    """
    origin = request.headers.get("origin")
    if not origin:
        return True
    parts = _origin_parts(origin)
    if parts is None:
        return False
    scheme, o_host, o_port = parts
    url = getattr(request, "url", None)
    req_scheme = getattr(url, "scheme", None)
    if req_scheme in ("http", "https") and scheme != req_scheme:
        return False
    host_raw = request.headers.get("host")
    if host_raw:
        host = _parse_authority(host_raw)
        if host is None:
            return False
        h_host, h_port = host
        if h_host == "testserver":
            return True  # 测试宿主名不是真实浏览器 Origin 主机
        expected_port = (
            h_port if h_port is not None else (443 if scheme == "https" else 80)
        )
        if o_host != h_host or o_port != expected_port:
            return False
    return True


def fetch_site_allowed(request: Request) -> bool:
    """拒跨站浏览器请求（Sec-Fetch-Site: cross-site）；非浏览器无此头放行。"""
    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    return site != "cross-site"


def token_valid(request: Request) -> bool:
    return request.headers.get(TOKEN_HEADER.lower()) == CONFIG_TOKEN


def _forbidden(error: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": error}, status_code=403)


def guard_api_request(request: Request) -> JSONResponse | None:
    """全部 /api/* 的浏览器信任边界（Host + 非安全方法的 Origin/Fetch Metadata）。"""
    path = getattr(getattr(request, "url", None), "path", "") or ""
    if not (path == "/api" or path.startswith("/api/")):
        return None
    if not host_allowed(request):
        return _forbidden("forbidden_host")
    method = (request.method or "").upper()
    if method in UNSAFE_METHODS and (
        not fetch_site_allowed(request) or not origin_allowed(request)
    ):
        return _forbidden("forbidden_origin")
    return None


def guard_config_write(request: Request) -> JSONResponse | None:
    """配置写防护：本机绑定 → Origin/Fetch Metadata → 令牌。

    非安全方法（POST/PUT/PATCH/DELETE）全部校验，避免 DELETE 之类绕过；
    GET/HEAD 不校验令牌（页面首屏要加载），Host 由 guard_api_request 校验。
    """
    if not is_loopback(request.client.host if request.client else None):
        return _forbidden("forbidden_host")
    method = (request.method or "").upper()
    if method not in UNSAFE_METHODS:
        return None
    if not fetch_site_allowed(request) or not origin_allowed(request):
        return _forbidden("forbidden_origin")
    if not token_valid(request):
        return _forbidden("forbidden_token")
    return None


def token_response_header() -> dict[str, str]:
    """同源页面据此取令牌。跨站页面读不到响应头内容（同源策略），因此安全。"""
    return {TOKEN_HEADER: CONFIG_TOKEN}


def profile_env_names(profile: str) -> dict[str, str]:
    """本机覆盖的环境变量名，沿用既有 API_KEY_<PROFILE> 的命名约定。"""
    suffix = profile.strip().upper()
    return {
        "baseUrl": f"BASE_URL_{suffix}",
        "apiPath": f"API_PATH_{suffix}",
        "model": f"MODEL_{suffix}",
        "apiKey": f"API_KEY_{suffix}",
    }


def safe_profile_path(root: Path, profile: str) -> Path:
    """校验 profile 名可安全用作环境变量后缀，且指向 root 内的文件。

    挡的是路径穿越：profile 来自请求体，`.` 与斜杠会让解析出的文件跑出 root。
    """
    name = profile.strip()
    if not name or not name.replace("-", "").replace("_", "").isalnum():
        raise ValueError("profile 名非法")
    resolved = (root / ".env").resolve()
    if resolved.parent != root.resolve():
        raise ValueError("目标文件不在应用根目录内")
    return resolved
