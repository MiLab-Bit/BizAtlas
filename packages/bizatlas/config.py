from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    bizatlas_mode: str = "snapshot"
    bizatlas_db_path: str = str(ROOT / "data" / "bizatlas.sqlite")
    bizatlas_db_dsn: str = ""  # 留空用本地 SQLite；部署时填 postgresql://... 启用 PG 后端（需单独迁移脚本）
    bizatlas_upload_dir: str = str(ROOT / "uploads")
    bizatlas_export_dir: str = str(ROOT / "exports")
    bizatlas_providers_registry: str = str(ROOT / "content" / "providers" / "registry.yaml")
    bizatlas_pipeline_config: str = str(ROOT / "content" / "pipeline" / "sources.yaml")
    bizatlas_rules_dir: str = str(ROOT / "content" / "rules")
    # 规则库单独一个 SQLite：规则热更新（NL 编译、确认/停用）与业务写入曾共用同一把
    # 写锁，WAL + busy_timeout 只是缓解。留空则落在业务库同目录的 rules.sqlite。
    bizatlas_rules_db_path: str = ""
    # 实时数据源（东财 F10 公开财报）：默认关闭。开启后 /v1/companies/{id}/sync-metrics
    # 与 scripts/sync_live_metrics.py 才会真的出网取数；演示/快照环境保持可复现。
    bizatlas_live_data_enabled: bool = False

    tushare_token: str = ""
    tianyancha_token: str = ""
    qichacha_token: str = ""  # 企查查开放平台 appkey
    qichacha_secret: str = ""  # 企查查开放平台 appsecret（签名用，与 appkey 成对）
    credit_bureau_token: str = ""  # 征信数据源令牌（百行/朴道/央行征信前置，接入时填）
    company_json_dir: str = str(ROOT / "content" / "fixtures" / "company_json")

    llm_provider: str = "openai_compatible"
    llm_api_base: str = ""
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"

    # 视觉解析分支（阶段 1）：默认关闭。开启后 PDF 解析会先做扫描件/印章/复杂表格
    # 检测；若检测到非纯文本版面且配置了 vision_backend，则走视觉抽取（带 bbox 坐标）。
    # 关闭或后端未配置时自动降级到纯文本解析，不影响现有逻辑。
    vision_enabled: bool = False
    vision_backend: str = ""  # vlm | ocr | ""（空=纯文本降级）
    vision_api_base: str = ""
    vision_api_key: str = ""
    vision_model: str = ""

    api_host: str = "127.0.0.1"
    api_port: int = 8000
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # —— 出站安全（SSRF 防护）——
    # 默认禁止服务端访问内网 / 本机 / 云元数据地址（用户填写的模型 baseUrl 也受此约束）。
    # 仅完全自托管、且内网模型服务确有必要时才打开；打开后防护失效。
    bizatlas_allow_private_outbound: bool = False

    # —— 阶段 3：企业化部署鉴权 ——
    # bizatlas_auth_disabled 默认 False：默认即启用鉴权。仅本地演示/离线脚本才显式设 true
    # （等价匿名 ADMIN 放行）。启用鉴权时 bizatlas_auth_secret 必须非空且 >= 32 字符，
    # 否则启动失败（见 validate_security_settings，绝不静默放行）。
    bizatlas_auth_disabled: bool = False
    bizatlas_auth_secret: str = ""

    # 报告完整性签名密钥（HMAC-SHA256）。生产态（鉴权开启）要求非空且 >= 32 字符，
    # 否则启动失败：缺失时 sign() 会回落到仓库内的开发密钥，等于防篡改签名人人可伪造。
    bizatlas_integrity_secret: str = ""

    # 一次性首管理员引导令牌：设非空时，/v1/admin/bootstrap 在系统无 admin 时可用。
    # 留空则该端点永久 401（禁用引导）。建议部署时生成一个强随机值。
    bizatlas_bootstrap_token: str = ""

    # —— 邮箱用户系统（身份基础设施）：令牌时效（秒）——
    # 访问令牌短时效（默认 15 分钟），刷新令牌长时效（默认 7 天）。
    bizatlas_token_access_ttl: int = 900
    bizatlas_token_refresh_ttl: int = 604800

    # —— 邮箱发信（SMTP）与邮箱验证/密码找回 ——
    # 复用 FastToken 的 QQ 邮箱授权码发信；smtp_enabled=false 时发信模块返回 None
    # （端点不发送，仅生成 token，便于离线/测试）。
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_use_ssl: bool = True  # 465→SSL；587→STARTTLS（设为 false）
    smtp_enabled: bool = False

    # 邮箱验证：开启后注册即置 email_verified=0 并发验证邮件，未验证账号登录被拦截。
    # 默认关闭以保持旧演示/测试无感（注册即视为已验证）。
    email_verification_enabled: bool = False
    email_base_url: str = "http://localhost:5173"  # 验证/重置链接的前端 base
    email_token_ttl: int = 3600  # 验证/重置 token 有效期（秒）

    # ---- Temporal 编排底座（可选）----
    # 关闭时全部走原同步路径；开启后长任务改由 Temporal 编排（需另起 Worker）。
    bizatlas_temporal_enabled: bool = False
    temporal_address: str = "localhost:7233"  # Temporal 前端地址
    temporal_namespace: str = "default"  # start-dev 默认命名空间；可 `temporal namespace create bizatlas`
    temporal_task_queue: str = "bizatlas-task-queue"  # Worker 轮询的任务队列

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def root(self) -> Path:
        return ROOT


class InsecureConfigError(RuntimeError):
    """安全配置不成立：宁可拒绝启动，也不带着「看起来开着、实际全放行」的状态上线。"""


@lru_cache
def get_settings() -> Settings:
    return Settings()


def validate_security_settings(settings: "Settings | None" = None) -> None:
    """启动期安全自检（fail-closed）。

    历史问题：鉴权开启但密钥为空时，各层 middleware 会把请求当匿名 ADMIN 放行，
    等于「配置写着启用、实际完全开放」。这里把这种模糊态变成启动失败。
    """
    s = settings or get_settings()
    if s.bizatlas_auth_disabled:
        return
    if not s.bizatlas_auth_secret:
        raise InsecureConfigError(
            "BIZATLAS_AUTH_DISABLED=false 但 BIZATLAS_AUTH_SECRET 为空：鉴权会退化成匿名放行。"
            "请注入密钥（>=32 字符），或本地演示显式设 BIZATLAS_AUTH_DISABLED=true。"
        )
    if len(s.bizatlas_auth_secret) < 32:
        raise InsecureConfigError(
            f"BIZATLAS_AUTH_SECRET 过短（{len(s.bizatlas_auth_secret)} 字符，要求 >=32）"
        )
    # 报告签名同理：开发密钥写在仓库里，留空等于「签名可被任何人重算」，防篡改失效。
    if not s.bizatlas_integrity_secret:
        raise InsecureConfigError(
            "BIZATLAS_AUTH_DISABLED=false 但 BIZATLAS_INTEGRITY_SECRET 为空：报告签名会回落到"
            "内置开发密钥，任何人可伪造。请注入 >=32 字符随机串。"
        )
    if len(s.bizatlas_integrity_secret) < 32:
        raise InsecureConfigError(
            f"BIZATLAS_INTEGRITY_SECRET 过短（{len(s.bizatlas_integrity_secret)} 字符，要求 >=32）"
        )
