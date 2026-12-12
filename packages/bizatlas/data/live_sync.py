"""把实时数据源的指标写进某家企业的指标集（带来源与报告期）。

合并口径（重要，别把它做成「一刷新就清空」）：
- 实时源覆盖的指标，用新值替换（旧的可能是手工录入或过期报告期）；
- 实时源给不出的指标（对外担保比例、股权质押率等），**保留库里已有的值**；
- 返回值里明确列出「取到了什么、哪些拿不到及原因」，报告侧据此显示数据缺口，
  而不是假装完整。

开关：`BIZATLAS_LIVE_DATA_ENABLED`，默认关闭。关闭时接口直接拒绝，避免演示环境
（快照模式）在无人察觉的情况下依赖外网。
"""

from __future__ import annotations

from typing import Any

from bizatlas.config import get_settings
from bizatlas.contracts.models import MetricValue
from bizatlas.data import repo
from bizatlas.data.providers_eastmoney import fetch_snapshot


class LiveDataDisabled(RuntimeError):
    """实时数据源未开启。"""


def live_data_enabled() -> bool:
    return bool(getattr(get_settings(), "bizatlas_live_data_enabled", False))


def sync_company_metrics(
    company_id: str,
    *,
    stock_code: str | None = None,
    org_id: str | None = None,
    fetcher=None,
) -> dict[str, Any]:
    """拉取并落库。fetcher 供测试注入，生产用东财。"""
    if not live_data_enabled():
        raise LiveDataDisabled("实时数据源未开启（BIZATLAS_LIVE_DATA_ENABLED=false）")

    company = repo.get_company(company_id, org_id=org_id)
    if not company:
        raise ValueError("company not found")

    code = (stock_code or company.get("stock_code") or "").strip()
    if not code:
        raise ValueError("该公司未绑定股票代码，请传 stock_code（如 600519）")

    snap = (fetcher or fetch_snapshot)(code)

    existing: list[MetricValue] = repo.load_metrics(company_id, org_id=org_id)
    fetched_names = {m.name for m in snap.metrics}
    merged: list[MetricValue] = list(snap.metrics)
    kept: list[str] = []
    for old in existing:
        if old.name in fetched_names:
            continue
        merged.append(old)
        kept.append(old.name)

    if stock_code and stock_code.strip() != (company.get("stock_code") or ""):
        repo.set_company_stock_code(company_id, stock_code.strip(), org_id=org_id)

    repo.replace_metrics(company_id, merged, org_id=org_id)
    return {
        "company_id": company_id,
        "stock_code": snap.stock_code,
        "report_period": snap.report_period.isoformat() if snap.report_period else None,
        "report_type": snap.report_type,
        "source": snap.raw_ref,
        "updated": [{"name": m.name, "value": m.value, "unit": m.unit} for m in snap.metrics],
        "kept": kept,
        "unavailable": snap.unavailable,
        "total_metrics": len(merged),
    }
