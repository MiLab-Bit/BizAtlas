"""租户（Org）上下文。

问题：业务表原先没有归属列，任何登录用户都能列出并读写全部企业/报告；
用别人的 ``company_id`` 调上传接口，``replace_metrics`` 会先 DELETE 再写，
等于能清空对方数据。

做法：
- 业务行统一带 ``org_id``；repo 层所有读写由「当前租户」驱动。
- 当前租户放在 ContextVar，由鉴权层在每个请求入口设置一次；
  线程 / 异步任务 / Temporal Activity 各自显式继承或注入，绝不回落到「全局」。
- 未设置租户时**直接报错**，不静默返回全表——宁可 500 也不要跨租户泄漏。

历史数据：迁移期存量行的 ``org_id`` 统一落 ``LEGACY_ORG_ID``，
再按需转给具体组织（见 docs/ORG_MIGRATION.md）。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator

# 开发/演示态（鉴权关闭）与历史数据的兜底组织
ANONYMOUS_ORG_ID = "org-anonymous"
LEGACY_ORG_ID = "org-legacy"

_org_id: ContextVar[str | None] = ContextVar("bizatlas_org_id", default=None)


class TenantContextMissing(RuntimeError):
    """当前调用没有租户上下文——拒绝执行，避免退化成全局查询。"""


def set_tenant(org_id: str) -> Token:
    if not org_id:
        raise TenantContextMissing("org_id 不能为空")
    return _org_id.set(org_id)


def reset_tenant(token: Token) -> None:
    _org_id.reset(token)


def try_current_org_id() -> str | None:
    return _org_id.get()


def current_org_id() -> str:
    org = _org_id.get()
    if not org:
        raise TenantContextMissing(
            "未设置租户上下文：请先 set_tenant(org_id)。"
            "脚本/离线任务用 tenant_scope(...) 显式声明归属。"
        )
    return org


@contextmanager
def tenant_scope(org_id: str) -> Iterator[str]:
    """临时切换租户（脚本、离线任务、Activity）。"""
    token = set_tenant(org_id)
    try:
        yield org_id
    finally:
        reset_tenant(token)
