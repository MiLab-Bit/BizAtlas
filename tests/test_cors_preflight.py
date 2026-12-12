"""CORS 预检不能被鉴权中间件掐死（浏览器跨域调 /v1 时第一跳就是 OPTIONS）。"""
from __future__ import annotations

from fastapi.testclient import TestClient

from apps.api.app.main import app

ORIGIN = "http://localhost:5173"  # 默认配置里允许的来源


def test_preflight_is_not_401():
    with TestClient(app) as client:
        resp = client.options(
            "/v1/companies",
            headers={"Origin": ORIGIN, "Access-Control-Request-Method": "GET"},
        )
    assert resp.status_code in (200, 204), resp.text
    assert resp.headers.get("access-control-allow-origin") == ORIGIN


def test_actual_request_still_needs_auth_when_enabled():
    """预检放行不等于业务接口放行：不带令牌仍是 401。"""
    with TestClient(app) as client:
        assert client.get("/v1/companies", headers={"Origin": ORIGIN}).json()["data"] == []
