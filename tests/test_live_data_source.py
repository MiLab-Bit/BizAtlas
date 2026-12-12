"""实时数据源（东财 F10）：字段映射、口径归一、失败如实降级、合并语义。

全部用 httpx.MockTransport，不打真网——CI 不能依赖外网可用性。
"""

from __future__ import annotations

import json

import httpx
import pytest
from bizatlas.contracts.models import MetricValue
from bizatlas.data import live_sync, repo
from bizatlas.data.providers_eastmoney import (
    LiveDataError,
    _secucode,
    fetch_snapshot,
)

MAIN_ROW = {
    "SECUCODE": "600519.SH",
    "REPORT_DATE": "2026-09-30 00:00:00",
    "REPORT_TYPE": "三季报",
    "ZCFZL": 11.9,
    "LD": 7.18,
    "SD": 5.55,
    "ROEJQ": 24.47,
    "XSMLL": 89.58,
    "NETCASH_OPERATE_PK": 84058979832.29,
    "PARENTNETPROFIT": 64467425981.95,
}

INCOME_ROW = {
    "REPORT_DATE": "2026-09-30 00:00:00",
    "TOTAL_PROFIT": 100.0,
    "FINANCE_EXPENSE": 20.0,
}


def _transport(rows: dict[str, dict], *, fail: bool = False) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if fail:
            raise httpx.ConnectError("boom", request=request)
        report = dict(httpx.QueryParams(request.url.params))["reportName"]
        row = rows.get(report)
        if row is None:
            return httpx.Response(200, json={"success": False, "message": "no such report"})
        return httpx.Response(
            200, json={"success": True, "result": {"data": [row]}}
        )

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    ("code", "expected"),
    [("600519", "600519.SH"), ("000001", "000001.SZ"), ("300750", "300750.SZ"), ("430047", "430047.BJ"), ("600519.SH", "600519.SH")],
)
def test_secucode(code, expected):
    assert _secucode(code) == expected


def test_secucode_rejects_garbage():
    with pytest.raises(LiveDataError):
        _secucode("ABC")


def test_fetch_maps_and_normalizes_percentages():
    snap = fetch_snapshot(
        "600519",
        transport=_transport({"RPT_F10_FINANCE_MAINFINADATA": MAIN_ROW, "RPT_DMSK_FN_INCOME": INCOME_ROW}),
    )
    got = {m.name: m.value for m in snap.metrics}
    assert snap.report_period.isoformat() == "2026-09-30"
    assert got["资产负债率"] == pytest.approx(0.119)
    assert got["ROE"] == pytest.approx(0.2447)
    assert got["流动比率"] == pytest.approx(7.18)
    assert got["经营现金流/净利润"] == pytest.approx(1.3039, abs=1e-3)
    # 利息保障 = (100+20)/20 = 6
    assert got["利息保障倍数"] == pytest.approx(6.0)
    # 每条指标都带来源与报告期，可回溯
    for m in snap.metrics:
        assert m.source and m.source.type == "api" and "600519.SH" in m.source.ref
        assert m.as_of.isoformat() == "2026-09-30"


def test_negative_interest_expense_is_reported_not_invented():
    snap = fetch_snapshot(
        "600519",
        transport=_transport(
            {
                "RPT_F10_FINANCE_MAINFINADATA": MAIN_ROW,
                "RPT_DMSK_FN_INCOME": {**INCOME_ROW, "FINANCE_EXPENSE": -366975810.84},
            }
        ),
    )
    assert "利息保障倍数" not in {m.name for m in snap.metrics}
    assert "净收益" in snap.unavailable["利息保障倍数"]
    # 公开财报没有的口径必须显式声明缺失
    assert "对外担保比例" in snap.unavailable and "股权质押率" in snap.unavailable


def test_network_failure_raises_live_data_error():
    with pytest.raises(LiveDataError):
        fetch_snapshot("600519", transport=_transport({}, fail=True))


def test_empty_result_raises():
    with pytest.raises(LiveDataError):
        fetch_snapshot("600519", transport=_transport({}))


def test_sync_requires_flag(monkeypatch):
    monkeypatch.setenv("BIZATLAS_LIVE_DATA_ENABLED", "false")
    from bizatlas.config import get_settings

    get_settings.cache_clear()
    with pytest.raises(live_sync.LiveDataDisabled):
        live_sync.sync_company_metrics("co-x")
    get_settings.cache_clear()


def test_sync_merges_and_keeps_manual_metrics(monkeypatch, tmp_path):
    monkeypatch.setenv("BIZATLAS_LIVE_DATA_ENABLED", "true")
    from bizatlas.config import get_settings
    from bizatlas.data.db import init_db
    from bizatlas.tenancy.context import tenant_scope

    get_settings.cache_clear()
    init_db()
    with tenant_scope("org-legacy"):
        co = repo.create_company("实时同步测试企业", "白酒")
        cid = co["id"]
        # 预置两个手工指标：一个会被实时值覆盖，一个源里没有要保留
        repo.replace_metrics(
            cid,
            [
                MetricValue(name="资产负债率", value=0.99, unit="ratio"),
                MetricValue(name="对外担保比例", value=0.3, unit="ratio"),
            ],
        )
        snap = fetch_snapshot(
            "600519",
            transport=_transport(
                {"RPT_F10_FINANCE_MAINFINADATA": MAIN_ROW, "RPT_DMSK_FN_INCOME": INCOME_ROW}
            ),
        )
        result = live_sync.sync_company_metrics(
            cid, stock_code="600519", fetcher=lambda code: snap
        )
        merged = {m.name: m.value for m in repo.load_metrics(cid)}

        assert merged["资产负债率"] == pytest.approx(0.119)  # 被实时值覆盖
        assert merged["对外担保比例"] == pytest.approx(0.3)  # 源里没有 → 保留
        assert "对外担保比例" in result["kept"]
        assert result["report_period"] == "2026-09-30"
        assert repo.get_company(cid)["stock_code"] == "600519"
        assert "股权质押率" in result["unavailable"]
    get_settings.cache_clear()


def test_sync_without_stock_code_fails_clearly(monkeypatch):
    monkeypatch.setenv("BIZATLAS_LIVE_DATA_ENABLED", "true")
    from bizatlas.config import get_settings
    from bizatlas.data.db import init_db
    from bizatlas.tenancy.context import tenant_scope

    get_settings.cache_clear()
    init_db()
    with tenant_scope("org-legacy"):
        cid = repo.create_company("无代码企业")["id"]
        with pytest.raises(ValueError, match="stock_code"):
            live_sync.sync_company_metrics(cid)
    get_settings.cache_clear()


def test_registry_declares_eastmoney_and_no_compliance_gap():
    """新数据源必须同时出现在注册表与合规声明里，否则就是「跑一套写一套」。"""
    from bizatlas.compliance.statement import load_compliance_statement
    from bizatlas.data.registry import load_registry

    ids = {p["id"] for p in load_registry()["providers"]}
    assert "eastmoney" in ids
    recon = load_compliance_statement()["reconciliation"]
    assert "eastmoney" not in recon["running_not_declared"]
    assert recon["running_not_declared"] == [], json.dumps(recon, ensure_ascii=False)
