"""API 请求/响应模型（从 main.py 下沉，路由与端点共用）。

main.py 曾同时承担应用装配、中间件、上传校验、SSE 格式化、供应商探测与全部
请求模型；模型定义被 11 个 router 反向 import，形成「main 先定义、底部再 import
router」的隐式顺序依赖。此处按职责拆开，main 只留装配。
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class CreateCompanyRequest(BaseModel):
    name: str
    industry: str = ""
    stock_code: str = Field(default="", max_length=16)  # 上市公司代码，如 600519（可空）


class SyncMetricsRequest(BaseModel):
    """从实时数据源（东财 F10 公开财报）同步指标。"""

    stock_code: str = Field(default="", max_length=16)


class PipelineSyncRequest(BaseModel):
    """触发一次多源接入管道同步；参数留空则该次同步覆盖全部启用源。"""

    source_id: str | None = Field(default=None, max_length=80)
    record_type: Literal["company", "financial", "operation", "relation"] | None = None
    mode: Literal["full", "incremental", "range"] = "incremental"
    start: str | None = Field(default=None, max_length=64)
    end: str | None = Field(default=None, max_length=64)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=160)
    batch_size: int | None = Field(default=None, ge=1, le=1000)
    max_attempts: int | None = Field(default=None, ge=1, le=10)
    resume_run_id: str | None = Field(default=None, max_length=80)


class CompanyEventRequest(BaseModel):
    """企业级事件登记（失信被执行 / 破产重整 / 重大诉讼…）。"""

    event: str = Field(min_length=1, max_length=64)
    value: bool = True
    source: str = Field(default="", max_length=200)
    as_of: str | None = None


class ReportRequest(BaseModel):
    company_id: str
    template_id: str = "risk_onepager"  # risk_onepager | credit_assessment
    confirm: bool = Field(default=False, description="True to write export files")


class NlRuleRequest(BaseModel):
    text: str
    activate: bool = False


class ChatRequest(BaseModel):
    message: str
    company_id: str | None = None
    fixture_id: str | None = None
    context: dict | None = None


class BackgroundStartRequest(BaseModel):
    company_name: str
    industry: str = ""


class BackgroundChatRequest(BaseModel):
    company_name: str
    message: str
    company_id: str | None = None
    fixture_id: str | None = None
    history: list[dict] | None = None


class AkshareFetchRequest(BaseModel):
    symbol: str
    company_id: str | None = None
    company_name: str | None = None


class StartWorkflowRequest(BaseModel):
    company_id: str | None = None
    fixture_id: str | None = None
    name: str | None = None
    industry: str = ""


class AdvanceWorkflowRequest(BaseModel):
    action: str  # sync | mark | analyze | report | submit
    confirm: bool = False
    manual_flags: dict[str, bool] | None = None


class ReviewRequest(BaseModel):
    decision: str  # approve | reject | return
    comment: str = ""


class RegisterRequest(BaseModel):
    email: str
    password: str
    nickname: str | None = None
    # P0-1：公开注册强制为 viewer，忽略客户端提交的 role（含 admin）。
    # 提权仅允许已有管理员后续操作（见 /v1/admin/bootstrap 一次性建首 admin）。
    role: Literal["viewer"] = "viewer"


class LoginRequest(BaseModel):
    email: str
    password: str


class RefreshRequest(BaseModel):
    refresh_token: str


class LogoutRequest(BaseModel):
    refresh_token: str


class RequestVerificationRequest(BaseModel):
    email: str


class PasswordResetRequestRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


class ApiKeyCreateRequest(BaseModel):
    name: str | None = None
    scopes: list[str] | None = None


class ApiKeyRotateRequest(BaseModel):
    key_id: str


class ApiKeyRevokeRequest(BaseModel):
    key_id: str


class AdminBootstrapRequest(BaseModel):
    email: str
    password: str
    token: str
    nickname: str | None = None


class ModelProviderCreateRequest(BaseModel):
    name: str
    provider: str
    apiKey: str
    baseUrl: str | None = None
    model: str | None = None
    slot: str = "text"  # 'text'（文本模型）或 'multimodal'（多模态模型）


class ModelProviderTestRequest(BaseModel):
    provider: str
    apiKey: str
    baseUrl: str | None = None
    model: str | None = None
