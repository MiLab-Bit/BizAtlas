"""FastAPI 应用装配：lifespan、中间件顺序、路由挂载。

此前这里还堆着 24 个请求模型、上传校验、SSE 格式化、供应商探测与鉴权中间件，
11 个 router 反向 `from apps.api.app.main import ...`，靠「main 先定义变量、
文件底部再 import router」的隐式顺序才不循环。现已按职责拆到：
schemas / upload_guard / sse / provider_probe / auth_middleware / meta。
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from bizatlas.config import InsecureConfigError, get_settings
from bizatlas.data.db import init_db
from bizatlas.tools.builtins import register_default_tools
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from apps.api.app.auth_middleware import AuthEnforcementMiddleware
from apps.api.app.meta import API_TITLE, API_VERSION
from apps.api.app.tenant_middleware import TenantContextMiddleware
from apps.api.audit_middleware import AuditMiddleware
from apps.api.observability_middleware import ObservabilityMiddleware

logger = logging.getLogger("bizatlas.api")
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 阶段 3：启动初始化（替代已废弃的 @app.on_event("startup")）
    init_db()
    register_default_tools()
    # Phase C：.env → platform LLM seed + 合规对账自检（缺口只告警）
    try:
        from bizatlas.bootstrap import run_startup_bootstrap

        boot = run_startup_bootstrap()
        app.state.bootstrap = boot
    except InsecureConfigError:
        # 安全配置不成立：直接终止启动，不能「带病对外服务」
        logger.error("startup aborted: insecure configuration (auth enabled without secret)")
        raise
    except Exception as exc:  # noqa: BLE001
        app.state.bootstrap = {"error": str(exc)}
    yield


app = FastAPI(title=API_TITLE, version=API_VERSION, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list or ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# 阶段 3：可观测中间件（请求 ID / 计数 / 耗时 / 结构化访问日志）
app.add_middleware(ObservabilityMiddleware)
app.add_middleware(AuditMiddleware)
app.add_middleware(TenantContextMiddleware)
app.add_middleware(AuthEnforcementMiddleware)

# ── 路由拆分（2026-10）：按域挂载，处理器见 app/routers/ ──
from apps.api.app.routers import (  # noqa: E402
    admin,
    analyze,
    auth,
    chat,
    companies,
    pipeline,
    providers,
    reports,
    risk,
    rules,
    system,
    workflows,
)

app.include_router(admin.router)
app.include_router(analyze.router)
app.include_router(auth.router)
app.include_router(chat.router)
app.include_router(companies.router)
app.include_router(pipeline.router)
app.include_router(providers.router)
app.include_router(reports.router)
app.include_router(risk.router)
app.include_router(rules.router)
app.include_router(system.router)
app.include_router(workflows.router)

from apps.api.app.routers_extra import router as _extra_router  # noqa: E402

app.include_router(_extra_router)
