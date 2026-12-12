from __future__ import annotations

from bizatlas.pipeline.models import RecordType
from bizatlas.pipeline.normalization import RecordNormalizer
from bizatlas.pipeline.sources import SourceSpec


def normalizer(**options) -> RecordNormalizer:
    return RecordNormalizer(SourceSpec(
        id="vendor", name="Vendor", adapter="json_file",
        datasets={k.value: {} for k in RecordType}, options=options,
    ))


def codes(record):
    return {issue.code for issue in record.issues}


def test_company_aliases_units_nulls_and_enum_are_canonical():
    rec = normalizer().normalize("vendor", "company", {
        "record_id": "c1", "企业名称": " 示例企业 ", "统一社会信用代码": "91310115ma1k4x2a1b",
        "注册资本": "1.5亿元", "经营状态": "在业", "成立日期": "2020年1月2日",
        "参保人数": "1,280", "股票代码": "600001.SH", "updatedAt": "2026-01-01T08:00:00+08:00",
        "businessScope": "--",
    })
    assert rec.ok
    assert rec.external_key == "source:vendor:c1"
    assert rec.payload["name"] == "示例企业"
    assert rec.payload["credit_code"] == "91310115MA1K4X2A1B"
    assert rec.payload["registered_capital"] == 150_000_000
    assert rec.payload["registered_capital_unit"] == "CNY"
    assert rec.payload["employee_count"] == 1280
    assert rec.payload["status"] == "active"
    assert rec.payload["stock_code"] == "600001"
    assert rec.payload["established_on"] == "2020-01-02"
    assert "business_scope" not in rec.payload
    assert rec.observed_at == "2026-01-01T00:00:00+00:00"


def test_company_required_format_enum_and_future_dates_are_quarantined():
    rec = normalizer().normalize("vendor", "company", {
        "name": "N/A", "creditCode": "bad", "regStatus": "新状态", "establishTime": "2999-01-01",
    })
    assert codes(rec) == {"REQUIRED_FIELD", "INVALID_FORMAT", "UNKNOWN_ENUM", "DATE_IN_FUTURE"}
    assert rec.raw["creditCode"] == "bad"


def test_financial_wide_record_normalizes_money_and_percentages():
    rec = normalizer().normalize("vendor", "financial", {
        "row_id": "f1", "companyName": "示例企业", "creditCode": "91310115MA1K4X2A1B",
        "reportPeriod": "2025-12-31", "reportType": "年报", "revenue": "2.5亿元",
        "netProfit": "(2,000)万元", "totalAssets": "80000万元", "totalLiabilities": "3.2亿元",
        "debtAssetRatio": "40%", "roe": 12, "grossProfitRatio": "0.25", "currentRatio": "1.8",
        "changeTime": "20260102",
    })
    assert rec.ok
    metrics = {m["name"]: m for m in rec.payload["metrics"]}
    assert metrics["营业收入"]["value"] == 250_000_000
    assert metrics["净利润"]["value"] == -20_000_000
    assert metrics["资产负债率"]["value"] == 0.4
    assert metrics["ROE"]["value"] == 0.12
    assert metrics["毛利率"]["value"] == 0.25
    assert metrics["流动比率"]["value"] == 1.8
    assert rec.payload["report_type"] == "annual"
    assert {w.code for w in rec.warnings} == {"PERCENT_INFERRED"}


def test_financial_long_record_and_custom_field_mapping():
    norm = normalizer(field_map={"financial": {"period": "custom_period"}})
    rec = norm.normalize("vendor", "financial", {
        "row_id": "row-1", "uscc": "91310115MA1K4X2A1B", "enterprise_name": "示例企业",
        "custom_period": "2025-06-30", "metric_name": "销售毛利率", "metric_value": "28.5",
        "value_unit": "%", "change_time": 1767225600000,
    })
    assert rec.ok
    assert rec.payload["period"] == "2025-06-30"
    assert rec.payload["report_type"] == "interim"
    assert rec.payload["metrics"] == [{"name": "毛利率", "value": 0.285, "unit": "ratio"}]


def test_invalid_numbers_currency_unit_and_unknown_metric_are_not_coerced():
    bad_bool = normalizer().normalize("vendor", "financial", {
        "company_name": "示例企业", "period": "2025-12-31", "revenue": True,
    })
    assert "INVALID_TYPE" in codes(bad_bool)
    bad_currency = normalizer().normalize("vendor", "financial", {
        "company_name": "示例企业", "period": "2025-12-31", "revenue": "10", "amount_unit": "USD",
    })
    assert "UNSUPPORTED_CURRENCY" in codes(bad_currency)
    unknown = normalizer().normalize("vendor", "financial", {
        "company_name": "示例企业", "period": "2025-12-31", "metric_name": "new_field", "metric_value": 1,
    })
    assert "UNKNOWN_METRIC" in codes(unknown)


def test_financial_cross_field_range_and_future_period_checks():
    rec = normalizer().normalize("vendor", "financial", {
        "company_name": "示例企业", "period": "2025-12-31", "total_assets": -1,
        "total_liabilities": 10, "capacity_utilization": "128%",
    })
    assert "CROSS_FIELD_CONSTRAINT" in codes(rec)
    assert "OUT_OF_RANGE" in codes(rec)
    future = normalizer().normalize("vendor", "financial", {
        "company_name": "示例企业", "period": "2999-12-31", "revenue": 1,
    })
    assert "DATE_IN_FUTURE" in codes(future)


def test_no_known_metric_exposes_possible_schema_drift():
    rec = normalizer().normalize("vendor", "financial", {
        "company_name": "示例企业", "period": "2025-12-31", "renamed_revenue": 100,
    })
    assert codes(rec) == {"NO_METRICS"}


def test_operation_period_fallback_and_integer_check():
    norm = normalizer()
    rec = norm.normalize("vendor", "operation", {
        "company_name": "示例企业", "employees": "25", "capacityUtilization": 80,
        "updated_at": "2025-12-31T12:00:00Z",
    })
    assert rec.ok
    assert rec.payload["period"] == "2025-12-31"
    assert {w.code for w in rec.warnings} == {"PERIOD_FROM_UPDATED_AT", "PERCENT_INFERRED"}
    bad = norm.normalize("vendor", "operation", {
        "company_name": "示例企业", "period": "2025-12-31", "employees": 2.5,
    })
    assert "INVALID_TYPE" in codes(bad)


def test_relation_normalization_and_cross_field_validation():
    rec = normalizer().normalize("vendor", "relation", {
        "record_id": "r1", "companyName": "甲公司", "targetName": "乙公司",
        "relationType": "保证", "amount": "500万元", "ratio": 10,
        "startDate": "2025-01-01", "endDate": "2025-12-31",
    })
    assert rec.ok
    assert rec.payload["relation_type"] == "guarantee"
    assert rec.payload["amount"] == 5_000_000
    assert rec.payload["ratio"] == 0.1
    bad = normalizer().normalize("vendor", "relation", {
        "companyName": "甲公司", "targetName": "乙公司", "relationType": "神秘关系",
        "startDate": "2026-02-01", "endDate": "2025-01-01",
    })
    assert codes(bad) == {"UNKNOWN_ENUM", "CROSS_FIELD_CONSTRAINT"}


def test_source_level_enum_and_unit_defaults():
    norm = normalizer(
        enums={"status": {"OPEN": "active"}, "relation_type": {"GUARANTEED_BY": "guarantee"}},
        units={"money": "万元", "ratio": "percent"},
    )
    company = norm.normalize("vendor", "company", {"name": "示例企业", "regStatus": "OPEN", "regCapital": 20})
    assert company.ok
    assert company.payload["status"] == "active"
    assert company.payload["registered_capital"] == 200_000
    metric = norm.normalize("vendor", "financial", {
        "company_name": "示例企业", "period": "2025-12-31", "roe": 1, "revenue": 20,
    })
    assert metric.ok
    values = {m["name"]: m["value"] for m in metric.payload["metrics"]}
    assert values["ROE"] == 0.01  # 源配置明确 1 表示 1%，不能靠大小猜测
    assert values["营业收入"] == 200_000
    relation = norm.normalize("vendor", "relation", {
        "company_name": "甲", "target_name": "乙", "relation_type": "GUARANTEED_BY",
    })
    assert relation.ok and relation.payload["relation_type"] == "guarantee"


def test_non_object_and_unexpected_values_are_returned_as_quality_issues():
    rec = normalizer().normalize("vendor", "company", "not-an-object")  # type: ignore[arg-type]
    assert codes(rec) == {"INVALID_RECORD", "REQUIRED_FIELD"}
    # 所有正常化结果在同一进程/不同进程都应产生稳定指纹。
    other = normalizer().normalize("vendor", "company", "not-an-object")  # type: ignore[arg-type]
    assert rec.fingerprint == other.fingerprint
