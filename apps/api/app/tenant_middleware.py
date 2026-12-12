"""请求级租户绑定中间件。

为什么不能只在依赖里 set：
FastAPI 的同步端点会被丢进线程池执行（``context.run(func)`` 拷贝的是**当时**的
上下文），而依赖函数体同样跑在另一个线程池副本里。依赖里 ``set_tenant()`` 改的是
那一份副本，端点里读到的仍是旧值——表现为「租户丢失」或「串租户」。

做法：在 ASGI 层解析一次主体（JWT / API Key / 演示态匿名管理员），把
``Principal`` 放进 ``scope["state"]``，并在整个下游调用期间持有租户上下文；
响应返回后再恢复。下游鉴权依赖直接复用这份主体，不再重复验签。
"""

from __future__ import annotations

import hashlib

from bizatlas.auth.rbac import Principal, TokenInvalid, anonymous_admin, verify_token
from bizatlas.config import get_settings
from bizatlas.identity import apikeys as _apikeys
from bizatlas.tenancy.context import ANONYMOUS_ORG_ID, reset_tenant, set_tenant
from bizatlas.tenancy.store import primary_org_for


def _bearer(scope) -> str | None:
    for key, value in scope.get("headers") or []:
        if key == b"authorization":
            raw = value.decode("latin-1").strip()
            if raw.lower().startswith("bearer "):
                return raw[7:].strip()
            return None
    return None


def resolve_principal(token: str | None) -> Principal | None:
    """无令牌 → None；令牌无效 → None（由接口层统一回 401）。"""
    settings = get_settings()
    if settings.bizatlas_auth_disabled or not settings.bizatlas_auth_secret:
        return anonymous_admin()
    if not token:
        return None
    # 1) Agent API Key（机器凭证）
    rec = _apikeys.get_api_key_by_hash(hashlib.sha256(token.encode("utf-8")).hexdigest())
    if rec and rec["status"] == "active":
        _apikeys.touch_api_key(rec["id"])
        owner = _apikeys.principal_for_owner(rec["owner_id"])
        return owner
    # 2) 人工 JWT
    try:
        return verify_token(token, settings.bizatlas_auth_secret)
    except TokenInvalid:
        return None


def org_of(principal: Principal | None) -> str | None:
    if principal is None:
        return None
    if principal.user_id in ("anonymous", ""):
        return ANONYMOUS_ORG_ID
    return primary_org_for(principal.user_id)


class TenantContextMiddleware:
    """纯 ASGI 中间件：解析主体 + 绑定租户 + 把主体放进 request.state。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        principal = resolve_principal(_bearer(scope))
        state = scope.setdefault("state", {})
        if principal is not None:
            state["principal"] = principal
            org = org_of(principal)
            if not org:
                await self.app(scope, receive, send)
                return
            token = set_tenant(org)
            try:
                await self.app(scope, receive, send)
            finally:
                reset_tenant(token)
            return
        # 未认证请求：不绑定租户，业务接口会在鉴权阶段 401；不会退化成跨租户查询
        await self.app(scope, receive, send)
