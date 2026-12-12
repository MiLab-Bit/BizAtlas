"""全局鉴权强制中间件（从 main.py 下沉）。

非公开 /v1/* 必须携带有效 Bearer 令牌；OPTIONS 预检放行交给 CORSMiddleware，
否则浏览器跨域请求会被 401 掐死。API Key 走哈希命中，JWT 走 verify_token。
"""
from __future__ import annotations

import hashlib

from bizatlas.auth.rbac import TokenInvalid, verify_token
from bizatlas.config import get_settings
from bizatlas.identity import apikeys as _apikeys
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

PUBLIC_PATHS = {
    "/v1/auth/register", "/v1/auth/login", "/v1/auth/refresh",
    "/v1/auth/logout", "/v1/auth/verify-email", "/v1/auth/request-verification",
    "/v1/auth/request-password-reset", "/v1/auth/reset-password",
    "/v1/auth/me", "/v1/auth/rbac",
    "/v1/auth/model-providers/presets",
    "/v1/admin/bootstrap",  # 一次性首 admin 引导，自身校验 token，无 admin 时才可用
    "/v1/health", "/v1/health/live", "/v1/health/ready",
    "/v1/metrics",
}


class AuthEnforcementMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path
        if request.method == "OPTIONS":
            # CORS 预检不带令牌：这里放行交给 CORSMiddleware 应答，否则跨域请求全被 401 掐死
            return await call_next(request)
        if not path.startswith("/v1/") or path in PUBLIC_PATHS:
            return await call_next(request)
        settings = get_settings()
        if settings.bizatlas_auth_disabled:
            return await call_next(request)
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return JSONResponse(
                status_code=401,
                content={"error": "UNAUTHENTICATED", "message": "Missing Bearer token"},
            )
        token = auth[len("Bearer ") :].strip()
        # 1) Agent API Key（机器凭证）：哈希命中且 active 即放行，具体权限由端点依赖再判
        rec = _apikeys.get_api_key_by_hash(hashlib.sha256(token.encode("utf-8")).hexdigest())
        if rec and rec["status"] == "active":
            _apikeys.touch_api_key(rec["id"])
            return await call_next(request)
        # 2) 人工 JWT
        try:
            verify_token(token, settings.bizatlas_auth_secret)
        except TokenInvalid:
            return JSONResponse(
                status_code=401,
                content={"error": "UNAUTHENTICATED", "message": "Invalid or expired token"},
            )
        return await call_next(request)
