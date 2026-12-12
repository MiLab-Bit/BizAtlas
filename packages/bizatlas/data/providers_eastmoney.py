"""东方财富（东财 F10）实时财务指标源：无密钥、单一 JSON 接口。

为什么不用 akshare：akshare 体积大（连带一串依赖），在 896MB/3.6G 单机上给
API 进程加 200MB+ RSS 不划算；东财 F10 的 data/v1/get 接口本身就是结构化
JSON，直连更可控，也更容易套出站守卫。

边界（不做的事）：
- 只取「可核对的公开财报字段」，字段名映射写在 `_INDICATOR_MAP` 里，未知字段
  直接忽略，不猜。
- 利息保障倍数只有在财务费用为正（真有净利息支出）时才计算；净利息收入的公司
  （如白酒）算出负值没有意义，宁可标记不可用，也不编一个数。
- 对外担保比例、股权质押率不在公开财报口径内，不由本模块提供。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

import httpx

from bizatlas.contracts.models import DataTier, MetricSource, MetricValue

BASE_URL = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
MAIN_REPORT = "RPT_F10_FINANCE_MAINFINADATA"
INCOME_REPORT = "RPT_DMSK_FN_INCOME"
SOURCE_NAME = "eastmoney"
TIMEOUT_SECONDS = 12.0


class LiveDataError(RuntimeError):
    """实时数据源取数失败（网络/字段/解析），调用方应如实降级而非伪造。"""


@dataclass
class LiveSnapshot:
    stock_code: str
    report_period: dt.date | None
    report_type: str
    metrics: list[MetricValue] = field(default_factory=list)
    unavailable: dict[str, str] = field(default_factory=dict)  # 指标名 -> 原因
    raw_ref: str = ""


def _secucode(stock_code: str) -> str:
    code = stock_code.strip().upper()
    if "." in code:
        return code
    if not code.isdigit() or len(code) != 6:
        raise LiveDataError(f"无法识别的股票代码：{stock_code}（需 6 位，如 600519）")
    if code.startswith(("60", "68", "90")):
        return f"{code}.SH"
    if code.startswith(("00", "30", "20")):
        return f"{code}.SZ"
    if code.startswith(("43", "83", "87", "92")):
        return f"{code}.BJ"
    raise LiveDataError(f"无法判断交易所：{stock_code}")


def _fetch(report: str, columns: str, secucode: str, *, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    params = {
        "reportName": report,
        "columns": columns,
        "filter": f'(SECUCODE="{secucode}")',
        "pageSize": "1",
        "sortColumns": "REPORT_DATE",
        "sortTypes": "-1",
        "source": "HSF10",
        "client": "PC",
    }
    from bizatlas.net.guard import OutboundURLRejected, validate_outbound_url

    try:
        validate_outbound_url(BASE_URL)
    except OutboundURLRejected as exc:
        raise LiveDataError(f"出站地址被安全策略拒绝：{exc}") from exc
    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False, transport=transport) as client:
            resp = client.get(BASE_URL, params=params)
    except httpx.HTTPError as exc:
        raise LiveDataError(f"东财接口请求失败：{type(exc).__name__}") from exc
    if resp.status_code != 200:
        raise LiveDataError(f"东财接口返回 {resp.status_code}")
    try:
        body = resp.json()
    except ValueError as exc:
        raise LiveDataError("东财接口返回非 JSON") from exc
    if not body.get("success") or not body.get("result"):
        raise LiveDataError(f"东财接口无数据：{body.get('message') or 'empty result'}")
    rows = body["result"].get("data") or []
    if not rows:
        raise LiveDataError("东财接口返回空记录")
    return rows[0]


def _pct(value: Any) -> float | None:
    """百分比字段转成 0-1 口径（资产负债率 11.9 → 0.119）。"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num:  # NaN
        return None
    return num / 100.0


def _num(value: Any) -> float | None:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return None if num != num else num


def _parse_period(raw: Any) -> dt.date | None:
    if not raw:
        return None
    try:
        return dt.date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def fetch_snapshot(
    stock_code: str, *, transport: httpx.BaseTransport | None = None
) -> LiveSnapshot:
    """拉取一家上市公司最新报告期的主要财务指标。"""
    secucode = _secucode(stock_code)
    main = _fetch(MAIN_REPORT, "ALL", secucode, transport=transport)
    period = _parse_period(main.get("REPORT_DATE"))
    report_type = str(main.get("REPORT_TYPE") or "")
    as_of = period
    ref = f"{SOURCE_NAME}:{MAIN_REPORT}:{secucode}:{period or 'unknown'}"
    source = MetricSource(type="api", ref=ref)

    snap = LiveSnapshot(
        stock_code=secucode.split(".")[0],
        report_period=period,
        report_type=report_type,
        raw_ref=ref,
    )

    def add(name: str, value: float | None, unit: str = "ratio", confidence: float = 0.9) -> None:
        if value is None:
            snap.unavailable[name] = "源字段缺失或非数值"
            return
        snap.metrics.append(
            MetricValue(
                name=name,
                value=round(float(value), 4),
                unit=unit,
                tier=DataTier.L1,
                as_of=as_of,
                source=source,
                confidence=confidence,
            )
        )

    add("资产负债率", _pct(main.get("ZCFZL")), confidence=0.92)
    add("流动比率", _num(main.get("LD")), confidence=0.9)
    add("速动比率", _num(main.get("SD")), confidence=0.9)
    add("ROE", _pct(main.get("ROEJQ")), confidence=0.9)
    add("销售毛利率", _pct(main.get("XSMLL")), confidence=0.9)

    # 经营现金流/净利润：两个绝对额相除，比源里现成的「经营现金流/营业收入」更贴我们的口径。
    ocf = _num(main.get("NETCASH_OPERATE_PK"))
    net_profit = _num(main.get("PARENTNETPROFIT"))
    if ocf is not None and net_profit not in (None, 0):
        add("经营现金流/净利润", ocf / net_profit, unit="x", confidence=0.85)
    else:
        snap.unavailable["经营现金流/净利润"] = "经营现金流或净利润缺失/为零"

    # 利息保障倍数：需要财务费用为正才有意义，否则如实标记不可用。
    try:
        income = _fetch(
            INCOME_REPORT, "REPORT_DATE,TOTAL_PROFIT,FINANCE_EXPENSE", secucode, transport=transport
        )
        total_profit = _num(income.get("TOTAL_PROFIT"))
        finance_expense = _num(income.get("FINANCE_EXPENSE"))
        if total_profit is None or finance_expense is None:
            snap.unavailable["利息保障倍数"] = "利润总额/财务费用缺失"
        elif finance_expense <= 0:
            snap.unavailable["利息保障倍数"] = "财务费用为净收益，利息保障倍数无意义"
        else:
            add("利息保障倍数", (total_profit + finance_expense) / finance_expense, unit="x", confidence=0.8)
    except LiveDataError as exc:
        snap.unavailable["利息保障倍数"] = f"利润表拉取失败：{exc}"

    snap.unavailable.setdefault("对外担保比例", "公开财报无此口径（需担保明细）")
    snap.unavailable.setdefault("股权质押率", "公开财报无此口径（需质押登记数据）")

    if not snap.metrics:
        raise LiveDataError(f"{secucode} 未解析到任何可用指标")
    return snap
