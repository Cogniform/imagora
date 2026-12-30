#!/usr/bin/env python3
"""统一浏览器信任边界（ASGI 全链路，不启端口 / 不装 httpx）。

覆盖：
- 伪造 Host 访问 /api/*（GET/POST/DELETE）一律 403 forbidden_host；
- 跨站 Origin / Sec-Fetch-Site: cross-site / 端口不一致 / 畸形 Origin 的 POST 被拒；
- DELETE /api/config/providers/{name} 也受 Origin + 令牌保护（不再被 method!=POST 绕过）；
- 正常同源 GET/POST 通过；GET /api/config 仍下发配置令牌；pytest 下 testserver 放行。
"""

import json

from core import config_guard as guard

HOST = "127.0.0.1:7860"
ORIGIN = "http://127.0.0.1:7860"


def _error(resp) -> str:
    return json.loads(resp.body).get("error", "")


def test_forged_host_rejected_on_all_api_routes(asgi_request):
    cases = [
        ("GET", "/api/config", "evil.example:7860", b""),
        ("GET", "/api/health/details", "evil.example:7860", b""),
        ("GET", "/api/history", "evil.example", b""),
        ("GET", "/api/image?path=whatever.png", "evil.example:7860", b""),
        ("POST", "/api/upload-ref", "evil.example:7860", b""),
        (
            "POST",
            "/api/budget/check",
            "evil.example:7860",
            b'{"count": 0, "size": "1024x1024"}',
        ),
        (
            "POST",
            "/api/generate",
            "evil.example:7860",
            b"prompt=x&size=1024x1024",
        ),
        ("DELETE", "/api/config/providers/nope", "evil.example:7860", b""),
    ]
    for method, path, host, body in cases:
        resp = asgi_request(
            method,
            path,
            headers={
                "host": host,
                "content-type": "application/json"
                if body.startswith(b"{")
                else "application/x-www-form-urlencoded",
                "origin": "http://evil.example:7860",
            },
            body=body,
        )
        assert resp.status == 403, (method, path, resp.status)
        assert _error(resp) == "forbidden_host", (method, path, resp.body)


def test_cross_site_post_generate_rejected(asgi_request):
    body = b"prompt=hello&size=1024x1024&allow_over_budget=true"

    evil_origin = asgi_request(
        "POST",
        "/api/generate",
        headers={
            "host": HOST,
            "origin": "https://evil.example",
            "content-type": "application/x-www-form-urlencoded",
        },
        body=body,
    )
    assert evil_origin.status == 403
    assert _error(evil_origin) == "forbidden_origin"

    cross_site = asgi_request(
        "POST",
        "/api/generate",
        headers={
            "host": HOST,
            "origin": ORIGIN,
            "sec-fetch-site": "cross-site",
            "content-type": "application/x-www-form-urlencoded",
        },
        body=body,
    )
    assert cross_site.status == 403
    assert _error(cross_site) == "forbidden_origin"

    wrong_port = asgi_request(
        "POST",
        "/api/budget/check",
        headers={
            "host": HOST,
            "origin": "http://127.0.0.1:9999",
            "content-type": "application/json",
        },
        body=b'{"count": 0, "size": "1024x1024"}',
    )
    assert wrong_port.status == 403
    assert _error(wrong_port) == "forbidden_origin"

    # 过去字符串切冒号会误放行的畸形 Origin
    trick = asgi_request(
        "POST",
        "/api/budget/check",
        headers={
            "host": HOST,
            "origin": "http://localhost:7860.evil.example",
            "content-type": "application/json",
        },
        body=b'{"count": 0, "size": "1024x1024"}',
    )
    assert trick.status == 403
    assert _error(trick) == "forbidden_origin"


def test_delete_config_provider_requires_origin_and_token(asgi_request):
    token_header = {guard.TOKEN_HEADER: guard.CONFIG_TOKEN}

    evil_origin = asgi_request(
        "DELETE",
        "/api/config/providers/nope",
        headers={"host": HOST, "origin": "https://evil.example", **token_header},
    )
    assert evil_origin.status == 403
    assert _error(evil_origin) == "forbidden_origin"

    missing_token = asgi_request(
        "DELETE",
        "/api/config/providers/nope",
        headers={"host": HOST, "origin": ORIGIN},
    )
    assert missing_token.status == 403
    assert _error(missing_token) == "forbidden_token"

    # 同源 + 合法令牌 → 通过守卫，进入路由后按业务校验返回 not_local（不是 403）
    passed = asgi_request(
        "DELETE",
        "/api/config/providers/nope",
        headers={"host": HOST, "origin": ORIGIN, **token_header},
    )
    assert passed.status == 400
    assert b"not_local" in passed.body


def test_same_origin_requests_pass_and_test_host_is_test_only(asgi_request):
    for host in ("127.0.0.1:7860", "localhost:7860", "[::1]:7860", "testserver"):
        resp = asgi_request("GET", "/api/health/details", headers={"host": host})
        assert resp.status == 200, (host, resp.status)

    ok = asgi_request(
        "POST",
        "/api/budget/check",
        headers={
            "host": HOST,
            "origin": ORIGIN,
            "content-type": "application/json",
        },
        body=b'{"count": 0, "size": "1024x1024"}',
    )
    assert ok.status == 200
    assert "allowed" in json.loads(ok.body)

    cfg = asgi_request("GET", "/api/config", headers={"host": HOST})
    assert cfg.status == 200
    assert cfg.headers.get("x-config-token") == guard.CONFIG_TOKEN


def test_host_and_origin_parser_edges():
    from starlette.requests import Request

    def req(headers, method="POST"):
        raw = [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in headers.items()
        ]
        scope = {
            "type": "http",
            "method": method,
            "scheme": "http",
            "path": "/api/generate",
            "headers": raw,
            "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 7860),
            "query_string": b"",
        }
        return Request(scope)

    assert guard.host_allowed(req({"host": "127.0.0.1:7860"}, "GET"))
    assert guard.host_allowed(req({"host": "localhost:7860"}, "GET"))
    assert guard.host_allowed(req({"host": "[::1]:7860"}, "GET"))
    assert not guard.host_allowed(req({"host": "127.0.0.1.evil.example:7860"}, "GET"))
    assert not guard.host_allowed(req({}, "GET"))
    assert guard.origin_allowed(
        req({"host": "127.0.0.1:7860", "origin": "http://127.0.0.1:7860"})
    )
    assert not guard.origin_allowed(
        req(
            {
                "host": "127.0.0.1:7860",
                "origin": "http://127.0.0.1:7860@evil.example",
            }
        )
    )
    assert not guard.origin_allowed(req({"host": "127.0.0.1:7860", "origin": "null"}))
    assert not guard.fetch_site_allowed(req({"sec-fetch-site": "cross-site"}))
    assert guard.fetch_site_allowed(req({"sec-fetch-site": "same-origin"}))
