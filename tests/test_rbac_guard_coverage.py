"""RBAC 门禁覆盖率：每个写/读接口都必须挂 guard，不能只靠全局中间件。

中间件只回答「有没有令牌」，guard 回答「这个角色能不能做这件事」。
历史问题：60 个路由只有 6 个挂了 guard，viewer（注册即得）可以建企业、上传覆盖
指标、发起研判、推进工作流。本测试把「新增路由忘了挂 guard」变成红灯。
"""
from __future__ import annotations

import pytest
from bizatlas.auth.rbac import Action, authorize
from bizatlas.tools.permissions import Role

from apps.api.app.main import app

# 真正的公开端点：注册/登录/找回/探针/引导（自身有令牌校验）
PUBLIC_PATHS = {
    "/v1/health",
    "/v1/healthz",
    "/v1/health/live",
    "/v1/health/ready",
    "/v1/fixtures",
    "/v1/metrics",
    "/v1/auth/register",
    "/v1/auth/login",
    "/v1/auth/refresh",
    "/v1/auth/logout",
    "/v1/auth/me",
    "/v1/auth/rbac",
    "/v1/auth/verify-email",
    "/v1/auth/request-verification",
    "/v1/auth/request-password-reset",
    "/v1/auth/reset-password",
    "/v1/auth/model-providers/presets",
    "/v1/admin/bootstrap",
}

# 自作用域端点：只能操作调用者自己的资源（API Key / 模型配置），
# 需要「已认证」但不需要额外权限域。
SELF_SCOPED_PREFIXES = ("/v1/auth/apikeys", "/v1/auth/model-providers")


def _route_names(route) -> set[str]:
    return {getattr(d.call, "__name__", "") for d in route.dependant.dependencies}


def _guarded_routes():
    out = []
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/v1"):
            continue
        if path in PUBLIC_PATHS:
            continue
        out.append((path, route))
    return out


def test_every_business_route_has_guard():
    missing = []
    for path, route in _guarded_routes():
        if path.startswith(SELF_SCOPED_PREFIXES):
            if not (_route_names(route) & {"_dep"}):
                missing.append(f"{path}（自作用域端点需至少挂 guard）")
            continue
        if "_dep" not in _route_names(route):
            missing.append(path)
    assert not missing, "以下路由没有挂 RBAC guard：" + ", ".join(sorted(missing))


@pytest.mark.parametrize(
    "action",
    [Action.DATA_WRITE, Action.MANAGE_COMPANIES],
)
def test_viewer_cannot_write(action):
    assert not authorize(Role.VIEWER, action)


@pytest.mark.parametrize(
    "action",
    [Action.DATA_WRITE, Action.MANAGE_COMPANIES, Action.EXPORT_REPORTS, Action.ANALYZE],
)
def test_analyst_can_write_and_analyze(action):
    assert authorize(Role.ANALYST, action)


def test_analyst_cannot_manage_rules_or_review():
    assert not authorize(Role.ANALYST, Action.MANAGE_RULES)
    assert not authorize(Role.ANALYST, Action.REVIEW_APPROVE)


def test_viewer_can_read():
    assert authorize(Role.VIEWER, Action.ANALYZE)


def _auth_headers(role: Role, secret: str = "test-guard-secret-" + "0" * 32) -> dict[str, str]:
    from bizatlas.auth.rbac import issue_token

    return {"Authorization": f"Bearer {issue_token(f'u-{role.value}', role, secret)}"}


@pytest.fixture()
def auth_on(monkeypatch):
    """开启生产鉴权（禁用 fail-open），测试结束后复原。"""
    from bizatlas.config import get_settings

    monkeypatch.setenv("BIZATLAS_AUTH_DISABLED", "false")
    monkeypatch.setenv("BIZATLAS_AUTH_SECRET", "test-guard-secret-" + "0" * 32)
    monkeypatch.setenv("BIZATLAS_INTEGRITY_SECRET", "test-integrity-secret-" + "0" * 32)
    get_settings.cache_clear()
    yield
    monkeypatch.delenv("BIZATLAS_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("BIZATLAS_AUTH_SECRET", raising=False)
    monkeypatch.delenv("BIZATLAS_INTEGRITY_SECRET", raising=False)
    get_settings.cache_clear()


def test_viewer_gets_403_on_write_endpoints(auth_on):
    from fastapi.testclient import TestClient

    headers = _auth_headers(Role.VIEWER)
    with TestClient(app) as client:  # 触发 lifespan：建表（api_keys 等）
        resp = client.post("/v1/companies", json={"name": "无权企业"}, headers=headers)
        assert resp.status_code == 403
        resp = client.post(
            "/v1/workflows/due-diligence", json={"company_id": "healthy"}, headers=headers
        )
        assert resp.status_code == 403


def test_analyst_can_create_company(auth_on):
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        resp = client.post(
            "/v1/companies", json={"name": "分析师企业"}, headers=_auth_headers(Role.ANALYST)
        )
    assert resp.status_code == 200
    assert resp.json()["data"]["name"] == "分析师企业"


def test_missing_token_still_401(auth_on):
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        assert client.get("/v1/companies").status_code == 401
