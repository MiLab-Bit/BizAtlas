from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from bizatlas.pipeline.connectors import parse_timestamp
from bizatlas.pipeline.models import (
    NormalizedRecord,
    QualityIssue,
    RecordType,
    content_fingerprint,
    stable_id,
)
from bizatlas.pipeline.sources import SourceSpec

NULL_VALUES = frozenset(
    {"", "-", "--", "n/a", "na", "none", "null", "nil", "无", "暂无", "未知", "未披露"}
)
UPDATED_FIELDS = (
    "updated_at", "updatedAt", "update_time", "modified_at", "change_time", "changeTime",
    "更新时间", "修改时间",
)
COMPANY_FIELDS = {
    "external_id": ("external_id", "record_id", "recordId", "row_id", "biz_id", "企业记录ID"),
    "credit_code": (
        "credit_code", "creditCode", "uscc", "unified_social_credit_code", "taxNumber",
        "company_credit_code", "source_credit_code", "统一社会信用代码", "统一信用代码",
    ),
    "name": ("company_name", "companyName", "enterprise_name", "企业名称", "公司名称", "企业"),
    "stock_code": ("stock_code", "stockCode", "symbol", "sec_code", "证券代码", "股票代码"),
}
COMPANY_ONLY_FIELDS = {
    "name": ("name", "company_name", "companyName", "enterprise_name", "企业名称", "公司名称", "名称"),
    "legal_person": ("legal_person", "legalPerson", "legalPersonName", "法人", "法定代表人"),
    "status": ("status", "regStatus", "reg_status", "经营状态", "登记状态"),
    "registered_capital": ("registered_capital", "regCapital", "reg_capital", "注册资本"),
    "established_on": ("established_on", "establishTime", "establish_time", "成立日期", "成立时间"),
    "company_type": ("company_type", "companyType", "companyOrgType", "企业类型"),
    "address": ("address", "regLocation", "reg_location", "注册地址", "住所"),
    "industry": ("industry", "行业", "行业门类"),
    "business_scope": ("business_scope", "businessScope", "经营范围"),
    "employee_count": ("employee_count", "socialStaffNum", "social_staff_num", "员工人数", "参保人数"),
}
STATUS_ENUM = {
    "存续": "active", "在业": "active", "开业": "active", "正常": "active", "active": "active",
    "注销": "cancelled", "cancelled": "cancelled", "吊销": "revoked", "revoked": "revoked",
    "迁出": "moved", "moved": "moved", "停业": "suspended", "suspended": "suspended",
    "其他": "other", "other": "other",
}
REPORT_ENUM = {
    "年报": "annual", "年度": "annual", "annual": "annual", "fy": "annual",
    "半年报": "interim", "中报": "interim", "interim": "interim", "h1": "interim",
    "一季报": "quarterly", "三季报": "quarterly", "季报": "quarterly", "quarterly": "quarterly",
    "q1": "quarterly", "q3": "quarterly", "其他": "other", "other": "other",
}
RELATION_ENUM = {
    "担保": "guarantee", "保证": "guarantee", "有限担保": "guarantee", "guarantee": "guarantee",
    "股东": "shareholder", "持股": "shareholder", "shareholder": "shareholder",
    "投资": "investment", "investment": "investment", "控制": "control", "control": "control",
    "法定代表人": "legal_representative", "legal_representative": "legal_representative",
    "关联交易": "transaction", "交易": "transaction", "transaction": "transaction",
    "供应": "supplier", "供应商": "supplier", "supplier": "supplier",
    "客户": "customer", "customer": "customer", "其他": "other", "other": "other",
}

# canonical metric -> (供应商字段别名, 数值类别)
METRIC_DEFS: dict[str, tuple[tuple[str, ...], str]] = {
    "营业收入": (("revenue", "operating_revenue", "total_revenue", "营业收入", "营收"), "money"),
    "净利润": (("net_profit", "netProfit", "profit", "净利润"), "money"),
    "经营现金流": (("operating_cash_flow", "ocf", "cash_flow", "经营活动现金流", "经营现金流"), "money"),
    "总资产": (("total_assets", "totalAssets", "资产总额", "总资产"), "money"),
    "总负债": (("total_liabilities", "totalLiabilities", "负债总额", "总负债"), "money"),
    "商誉": (("goodwill", "商誉"), "money"),
    "流动比率": (("current_ratio", "currentRatio", "流动比率"), "ratio"),
    "速动比率": (("quick_ratio", "quickRatio", "速动比率"), "ratio"),
    "资产负债率": (("debt_ratio", "debt_to_asset", "debtAssetRatio", "资产负债率", "杠杆率"), "ratio_pct"),
    "利息保障倍数": (("interest_coverage", "interestCoverage", "利息保障倍数"), "ratio"),
    "ROE": (("roe", "ROE", "return_on_equity", "净资产收益率"), "ratio_pct"),
    "毛利率": (("gross_margin", "grossProfitRatio", "销售毛利率", "毛利率"), "ratio_pct"),
    "经营现金流/净利润": (("cash_profit_ratio", "ocf_net_profit", "经营现金流/净利润"), "ratio"),
    "商誉占比": (("goodwill_ratio", "goodwillRatio", "商誉占比"), "ratio_pct"),
    "客户集中度": (("customer_concentration", "customerConcentration", "客户集中度"), "ratio_pct"),
    "供应商集中度": (("supplier_concentration", "supplierConcentration", "供应商集中度"), "ratio_pct"),
    "产能利用率": (("capacity_utilization", "capacityUtilization", "产能利用率"), "ratio_pct"),
    "行业营收增速": (("industry_revenue_growth", "industryRevenueGrowth", "行业营收增速"), "ratio_pct"),
    "对外担保比例": (("guarantee_ratio", "guaranteeRatio", "对外担保比例"), "ratio_pct"),
    "关联交易占比": (("related_transaction_ratio", "relatedPartyRatio", "关联交易占比"), "ratio_pct"),
    "股权质押率": (("pledge_ratio", "pledgeRatio", "股权质押率"), "ratio_pct"),
    "员工人数": (("employee_count", "employees", "socialStaffNum", "员工人数", "参保人数"), "count"),
    "订单数": (("order_count", "orders", "订单数", "订单量"), "count"),
}
MONEY_NAMES = {name for name, (_, kind) in METRIC_DEFS.items() if kind == "money"}
RATIO_NAMES = {name for name, (_, kind) in METRIC_DEFS.items() if kind.startswith("ratio")}
PERCENT_RANGES = {
    "资产负债率": (0, 5), "ROE": (-5, 5), "毛利率": (-1, 1),
    "商誉占比": (0, 1), "客户集中度": (0, 1), "供应商集中度": (0, 1),
    "产能利用率": (0, 1), "对外担保比例": (0, 5), "关联交易占比": (0, 1),
    "股权质押率": (0, 1), "行业营收增速": (-5, 20),
}


def _is_null(value: Any, extra_nulls: set[str]) -> bool:
    return value is None or (isinstance(value, str) and value.strip().casefold() in extra_nulls)


def _path_get(raw: dict[str, Any], path: str) -> Any:
    value: Any = raw
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _normal_name(value: str) -> str:
    return re.sub(r"\s+", "", value).casefold()


def _issue(code: str, field: str, message: str) -> QualityIssue:
    return QualityIssue(code=code, field=field, message=message)


def _warning(code: str, field: str, message: str) -> QualityIssue:
    return QualityIssue(code=code, field=field, message=message, severity="warning")


class RecordNormalizer:
    """确定性标准化；任何单条记录错误都转换为 QualityIssue，而非中断整批。"""

    def __init__(self, spec: SourceSpec | None = None) -> None:
        options = spec.options if spec else {}
        self.field_map = dict(options.get("field_map") or {})
        self.defaults = dict(options.get("units") or {})
        self.enums = {
            "status": dict(STATUS_ENUM), "report_type": dict(REPORT_ENUM),
            "relation_type": dict(RELATION_ENUM),
        }
        for field, mapping in (options.get("enums") or {}).items():
            if field in self.enums:
                self.enums[field].update({str(k).strip().casefold(): str(v) for k, v in mapping.items()})
        self.nulls = {v.casefold() for v in NULL_VALUES} | {
            str(v).strip().casefold() for v in options.get("null_values", [])
        }

    def _pick(
        self, raw: dict[str, Any], field: str, defaults: Iterable[str], record_type: str
    ) -> Any:
        configured = (self.field_map.get(record_type) or {}).get(field)
        aliases = ([configured] if isinstance(configured, str) else list(configured or [])) + list(defaults)
        for alias in aliases:
            value = _path_get(raw, alias)
            if not _is_null(value, self.nulls):
                return value
        return None

    def _enum(self, field: str, value: Any) -> str | None:
        return self.enums[field].get(str(value).strip().casefold())

    def _company_ref(self, raw: dict[str, Any], record_type: str) -> dict[str, Any]:
        company_fields = dict(COMPANY_FIELDS)
        if record_type == RecordType.COMPANY.value:
            company_fields.update(COMPANY_ONLY_FIELDS)
        result: dict[str, Any] = {}
        for field, aliases in company_fields.items():
            value = self._pick(raw, field, aliases, record_type)
            if value is not None:
                result[field] = str(value).strip() if field not in {"employee_count"} else value
        if result.get("credit_code"):
            result["credit_code"] = re.sub(r"\s+", "", str(result["credit_code"])).upper()
        if result.get("stock_code"):
            result["stock_code"] = str(result["stock_code"]).strip().split(".")[0]
        return result

    @staticmethod
    def _company_key(company: dict[str, Any], source_id: str) -> str | None:
        if company.get("credit_code"):
            return f"credit:{company['credit_code']}"
        if company.get("stock_code"):
            return f"stock:{company['stock_code']}"
        if company.get("name"):
            return f"name:{_normal_name(str(company['name']))}"
        if company.get("external_id"):
            return f"source:{source_id}:{company['external_id']}"
        return None

    def _number(
        self,
        value: Any,
        kind: str,
        *,
        unit: Any = None,
        field: str = "",
    ) -> tuple[float | int | None, str, QualityIssue | None, list[QualityIssue]]:
        warnings: list[QualityIssue] = []
        if _is_null(value, self.nulls):
            return None, "CNY" if kind == "money" else ("count" if kind == "count" else "ratio"), None, warnings
        if isinstance(value, bool) or isinstance(value, (dict, list)):
            return None, "", _issue("INVALID_TYPE", field, f"{field} 必须是有限数值"), warnings
        text = str(value).strip()
        negative_parentheses = text.startswith("(") and ")" in text
        if negative_parentheses:
            closing = text.index(")")
            text = text[1:closing] + text[closing + 1:]
        text = text.replace(",", "").replace("，", "").replace("¥", "").replace("￥", "").strip()
        explicit_unit = str(unit).strip() if not _is_null(unit, self.nulls) else ""
        lowered = text.casefold()
        unit_hint = explicit_unit.casefold()
        factor = Decimal(1)
        canonical_unit = "ratio"
        if kind == "money":
            canonical_unit = "CNY"
            money_units = {
                "元": 1, " yuan": 1, "yuan": 1, "cny": 1, "rmb": 1,
                "万": 1e4, "万元": 1e4, "万 元": 1e4, "wan": 1e4, "k": 1e3,
                "亿": 1e8, "亿元": 1e8, "亿 元": 1e8, "yi": 1e8,
                "m": 1e6, "b": 1e9,
            }
            default_money = str(self.defaults.get("money", "yuan")).casefold()
            unit_hint = unit_hint or default_money
            matched = False
            for suffix, multiplier in sorted(money_units.items(), key=lambda p: -len(p[0])):
                if lowered.endswith(suffix.strip()) and suffix.strip():
                    text = text[: -len(suffix.strip())].strip()
                    factor = Decimal(str(multiplier))
                    matched = True
                    break
            if not matched:
                if unit_hint in {"usd", "hkd", "eur", "$", "美元", "港币", "欧元"}:
                    return None, "", _issue("UNSUPPORTED_CURRENCY", field, "非人民币金额需先配置汇率，不能静默换算"), warnings
                if unit_hint not in money_units:
                    return None, "", _issue("UNKNOWN_UNIT", field, f"无法识别金额单位 {explicit_unit!r}"), warnings
                factor = Decimal(str(money_units[unit_hint]))
        elif kind.startswith("ratio"):
            if kind == "ratio_pct":
                unit_hint = unit_hint or str(self.defaults.get("ratio", "")).strip().casefold()
            is_percent = "%" in text or "％" in text or unit_hint in {"%", "％", "percent", "百分比", "百分数"}
            text = text.rstrip("%％").strip()
            factor = Decimal("0.01") if is_percent else Decimal(1)
            if unit_hint and not is_percent and unit_hint not in {"ratio", "小数", "1", ""}:
                return None, "", _issue("UNKNOWN_UNIT", field, f"无法识别比率单位 {explicit_unit!r}"), warnings
        elif kind == "count":
            canonical_unit = "count"
            if unit_hint and unit_hint not in {"count", "人", "个", "笔", "单"}:
                return None, "", _issue("UNKNOWN_UNIT", field, f"无法识别计数单位 {explicit_unit!r}"), warnings
        try:
            number = Decimal(text) * factor
            if negative_parentheses:
                number = -number
            value_float = float(number)
        except (InvalidOperation, ValueError, OverflowError):
            return None, "", _issue("INVALID_TYPE", field, f"{field} 不是合法数值: {value!r}"), warnings
        if not math.isfinite(value_float):
            return None, "", _issue("INVALID_NUMBER", field, f"{field} 不能是 NaN 或无穷大"), warnings
        if kind == "ratio_pct" and not explicit_unit and unit_hint not in {"%", "％", "percent", "百分比", "百分数"} and "%" not in str(value) and "％" not in str(value) and abs(value_float) > 1.5:
            value_float /= 100.0
            warnings.append(_warning("PERCENT_INFERRED", field, f"{field} 按百分数自动换算为小数"))
        if kind == "count" and value_float != int(value_float):
            return None, "", _issue("INVALID_TYPE", field, f"{field} 必须是整数"), warnings
        normalized_value: float | int = int(value_float) if kind == "count" else round(value_float, 12)
        return normalized_value, canonical_unit, None, warnings

    def _observed_at(self, raw: dict[str, Any], record_type: str) -> tuple[str | None, QualityIssue | None]:
        value = self._pick(raw, "updated_at", UPDATED_FIELDS, record_type)
        if value is None:
            return None, None
        parsed = parse_timestamp(value)
        if parsed is None:
            return None, _issue("INVALID_DATE", "updated_at", f"无法解析更新时间: {value!r}")
        return parsed, None

    def normalize(self, source_id: str, record_type: str, raw: dict[str, Any]) -> NormalizedRecord:
        if not isinstance(raw, dict):
            raw = {"value": raw}
            forced = [_issue("INVALID_RECORD", "", "记录必须是 JSON 对象")]
        else:
            forced = []
        try:
            if record_type == RecordType.COMPANY.value:
                return self._company(source_id, raw, forced)
            if record_type in {RecordType.FINANCIAL.value, RecordType.OPERATION.value}:
                return self._metrics(source_id, record_type, raw, forced)
            if record_type == RecordType.RELATION.value:
                return self._relation(source_id, raw, forced)
            raise ValueError(f"未知记录类型: {record_type}")
        except Exception as exc:  # noqa: BLE001 - 最后防线：坏记录也必须留下原始证据
            key = f"raw:{content_fingerprint(raw)}"
            return NormalizedRecord(
                source_id=source_id, record_type=record_type, external_key=key, payload={}, raw=raw,
                issues=forced + [_issue("NORMALIZATION_ERROR", "", f"{type(exc).__name__}: {exc}")],
                fingerprint=content_fingerprint(raw),
            )

    def _finish(
        self,
        source_id: str,
        record_type: str,
        external_key: str,
        company_key: str | None,
        payload: dict[str, Any],
        raw: dict[str, Any],
        observed_at: str | None,
        issues: list[QualityIssue],
        warnings: list[QualityIssue],
    ) -> NormalizedRecord:
        if not external_key:
            external_key = f"raw:{content_fingerprint(raw)}"
        fingerprint = content_fingerprint({
            "record_type": record_type, "external_key": external_key,
            "company_key": company_key, "payload": payload,
        })
        return NormalizedRecord(
            source_id=source_id, record_type=record_type, external_key=external_key,
            company_key=company_key, payload=payload, raw=raw, observed_at=observed_at,
            fingerprint=fingerprint, issues=issues, warnings=warnings,
        )

    def _company(
        self, source_id: str, raw: dict[str, Any], issues: list[QualityIssue]
    ) -> NormalizedRecord:
        warnings: list[QualityIssue] = []
        payload = self._company_ref(raw, RecordType.COMPANY.value)
        observed, error = self._observed_at(raw, RecordType.COMPANY.value)
        if error:
            issues.append(error)
        payload["updated_at"] = observed
        if not payload.get("name"):
            issues.append(_issue("REQUIRED_FIELD", "name", "企业名称不能为空"))
        credit = payload.get("credit_code")
        if credit and not re.fullmatch(r"[0-9A-Z]{18}", str(credit)):
            issues.append(_issue("INVALID_FORMAT", "credit_code", "统一社会信用代码必须是18位大写字母或数字"))
        stock = payload.get("stock_code")
        if stock and not re.fullmatch(r"[0-9A-Z]{4,12}", str(stock)):
            issues.append(_issue("INVALID_FORMAT", "stock_code", "股票代码格式非法"))
        status = payload.get("status")
        if status is not None:
            normalized = self._enum("status", status)
            if normalized is None:
                issues.append(_issue("UNKNOWN_ENUM", "status", f"未知企业经营状态: {status!r}"))
            else:
                payload["status"] = normalized
        for field, kind in (("registered_capital", "money"), ("employee_count", "count")):
            value = payload.get(field)
            if value is None:
                continue
            unit = self._pick(raw, f"{field}_unit", (f"{field}_unit", "amount_unit", "money_unit", "注册资本单位"), RecordType.COMPANY.value)
            number, canonical_unit, error, warns = self._number(value, kind, unit=unit, field=field)
            warnings.extend(warns)
            if error:
                issues.append(error)
            else:
                payload[field] = number
                payload[f"{field}_unit"] = canonical_unit
        established = payload.get("established_on")
        if established is not None:
            parsed = parse_timestamp(established)
            if parsed is None:
                issues.append(_issue("INVALID_DATE", "established_on", f"无法解析成立日期: {established!r}"))
            else:
                payload["established_on"] = parsed[:10]
                if parsed[:10] > datetime.now(UTC).date().isoformat():
                    issues.append(_issue("DATE_IN_FUTURE", "established_on", "成立日期不能晚于今天"))
        for field, minimum, maximum in (("registered_capital", 0, 1e15), ("employee_count", 0, 1e10)):
            value = payload.get(field)
            if isinstance(value, (int, float)) and not minimum <= value <= maximum:
                issues.append(_issue("OUT_OF_RANGE", field, f"{field} 超出允许范围 [{minimum}, {maximum}]"))
        company_key = self._company_key(payload, source_id)
        external_key = (
            f"source:{source_id}:{payload['external_id']}" if payload.get("external_id") else company_key or ""
        )
        return self._finish(source_id, RecordType.COMPANY.value, external_key, company_key, payload, raw, observed, issues, warnings)

    def _metrics(
        self, source_id: str, record_type: str, raw: dict[str, Any], issues: list[QualityIssue]
    ) -> NormalizedRecord:
        warnings: list[QualityIssue] = []
        company = self._company_ref(raw, record_type)
        company_key = self._company_key(company, source_id)
        if not company_key:
            issues.append(_issue("REQUIRED_FIELD", "company", "缺少可定位企业的信用代码、股票代码、名称或外部ID"))
        period_raw = self._pick(raw, "period", ("period", "report_period", "reportPeriod", "report_date", "reportDate", "as_of", "asOf", "报告期", "截止日期"), record_type)
        observed, error = self._observed_at(raw, record_type)
        if error:
            issues.append(error)
        if period_raw is None and record_type == RecordType.OPERATION.value and observed:
            period_raw = observed
            warnings.append(_warning("PERIOD_FROM_UPDATED_AT", "period", "经营数据缺少期间，使用更新时间"))
        period = parse_timestamp(period_raw)[:10] if period_raw is not None and parse_timestamp(period_raw) else None
        if not period:
            issues.append(_issue("REQUIRED_FIELD" if period_raw is None else "INVALID_DATE", "period", "报告期/经营期间必须是合法日期"))
        elif period > datetime.now(UTC).date().isoformat():
            issues.append(_issue("DATE_IN_FUTURE", "period", "报告期不能晚于今天"))
        report_raw = self._pick(raw, "report_type", ("report_type", "reportType", "报告类型", "报表类型"), record_type)
        report_type = "other"
        if report_raw is not None:
            mapped = self._enum("report_type", report_raw)
            if mapped is None:
                issues.append(_issue("UNKNOWN_ENUM", "report_type", f"未知报告类型: {report_raw!r}"))
            else:
                report_type = mapped
        elif period and record_type == RecordType.FINANCIAL.value:
            report_type = "annual" if period.endswith("12-31") else ("interim" if period.endswith("06-30") else "quarterly")
        metrics: list[dict[str, Any]] = []
        long_name = self._pick(raw, "metric_name", ("metric_name", "metricName", "metric", "metric_code", "指标名称", "指标"), record_type)
        long_value = self._pick(raw, "metric_value", ("metric_value", "metricValue", "指标值", "数值"), record_type)
        defs = METRIC_DEFS
        if long_name is not None:
            canonical = next((name for name, (aliases, _) in defs.items() if str(long_name).strip().casefold() in {name.casefold(), *(a.casefold() for a in aliases)}), None)
            if canonical is None:
                issues.append(_issue("UNKNOWN_METRIC", "metric_name", f"未登记的指标名: {long_name!r}"))
            else:
                defs = {canonical: ((str(long_name),), METRIC_DEFS[canonical][1])}
                raw = {**raw, str(long_name): long_value}
        for name, (aliases, kind) in defs.items():
            if long_name is not None and name not in defs:
                continue
            value = self._pick(raw, name, aliases, record_type)
            if value is None:
                continue
            if long_name is not None:
                unit = self._pick(raw, "unit", ("unit", "value_unit", "valueUnit", "单位", "金额单位"), record_type)
            elif kind == "money":
                unit = self._pick(raw, f"{name}_unit", (f"{name}_unit", f"{aliases[0]}_unit", "amount_unit", "money_unit", "金额单位"), record_type)
            else:
                unit_aliases = (f"{name}_unit", f"{aliases[0]}_unit", "ratio_unit", "比率单位") if kind.startswith("ratio") else (f"{name}_unit", f"{aliases[0]}_unit", "count_unit", "计数单位")
                unit = self._pick(raw, f"{name}_unit", unit_aliases, record_type)
            number, canonical_unit, error, warns = self._number(value, kind, unit=unit, field=name)
            warnings.extend(warns)
            if error:
                issues.append(error)
                continue
            if number is None:
                continue
            minimum, maximum = PERCENT_RANGES.get(name, (-1e15, 1e15) if kind == "money" else (0, 1e12) if kind == "count" else (-1e6, 1e6))
            if not minimum <= number <= maximum:
                issues.append(_issue("OUT_OF_RANGE", name, f"{name}={number} 超出范围 [{minimum}, {maximum}]"))
            metrics.append({"name": name, "value": number, "unit": canonical_unit})
        if not metrics and not any(i.code in {"INVALID_TYPE", "INVALID_NUMBER", "UNKNOWN_METRIC", "OUT_OF_RANGE"} for i in issues):
            issues.append(_issue("NO_METRICS", "metrics", "没有可识别的指标；可能发生字段名变化"))
        assets = next((m["value"] for m in metrics if m["name"] == "总资产"), None)
        liabilities = next((m["value"] for m in metrics if m["name"] == "总负债"), None)
        if assets is not None and assets < 0 or liabilities is not None and liabilities < 0:
            issues.append(_issue("CROSS_FIELD_CONSTRAINT", "total_assets,total_liabilities", "总资产和总负债不能为负数"))
        external = self._pick(raw, "external_id", COMPANY_FIELDS["external_id"], record_type)
        external_key = str(external).strip() if external is not None else stable_id("record", company_key or "unknown", period or "unknown", report_type, length=32)
        payload = {
            "company": company, "period": period, "report_type": report_type,
            "metrics": metrics, "updated_at": observed,
        }
        return self._finish(source_id, record_type, external_key, company_key, payload, raw, observed, issues, warnings)

    def _relation(
        self, source_id: str, raw: dict[str, Any], issues: list[QualityIssue]
    ) -> NormalizedRecord:
        warnings: list[QualityIssue] = []
        company = self._company_ref(raw, RecordType.RELATION.value)
        company_key = self._company_key(company, source_id)
        if not company_key:
            issues.append(_issue("REQUIRED_FIELD", "source_company", "关联数据缺少源企业标识"))
        target = {
            "name": self._pick(raw, "target_name", ("target_name", "targetName", "related_company", "dst_name", "关联方名称", "目标企业"), RecordType.RELATION.value),
            "credit_code": self._pick(raw, "target_credit_code", ("target_credit_code", "targetCreditCode", "target_uscc", "关联方信用代码"), RecordType.RELATION.value),
        }
        target = {k: str(v).strip() for k, v in target.items() if not _is_null(v, self.nulls)}
        if not target:
            issues.append(_issue("REQUIRED_FIELD", "target", "关联目标名称或信用代码不能为空"))
        relation_raw = self._pick(raw, "relation_type", ("relation_type", "relationType", "rel", "relation", "关系类型", "关联关系"), RecordType.RELATION.value)
        relation = self._enum("relation_type", relation_raw) if relation_raw is not None else None
        if relation is None:
            issues.append(_issue("UNKNOWN_ENUM" if relation_raw is not None else "REQUIRED_FIELD", "relation_type", f"未知关联关系: {relation_raw!r}"))
        observed, error = self._observed_at(raw, RecordType.RELATION.value)
        if error:
            issues.append(error)
        dates: dict[str, str | None] = {}
        for field, aliases in (("start_date", ("start_date", "startDate", "开始日期")), ("end_date", ("end_date", "endDate", "结束日期"))):
            value = self._pick(raw, field, aliases, RecordType.RELATION.value)
            parsed = parse_timestamp(value) if value is not None else None
            if value is not None and parsed is None:
                issues.append(_issue("INVALID_DATE", field, f"无法解析日期: {value!r}"))
            dates[field] = parsed[:10] if parsed else None
        if dates["start_date"] and dates["end_date"] and dates["end_date"] < dates["start_date"]:
            issues.append(_issue("CROSS_FIELD_CONSTRAINT", "start_date,end_date", "结束日期不能早于开始日期"))
        payload: dict[str, Any] = {
            "source": company, "target": target, "relation_type": relation,
            **dates, "updated_at": observed,
        }
        amount = self._pick(raw, "amount", ("amount", "guarantee_amount", "transaction_amount", "金额", "担保金额"), RecordType.RELATION.value)
        if amount is not None:
            unit = self._pick(raw, "amount_unit", ("amount_unit", "money_unit", "金额单位"), RecordType.RELATION.value)
            value, canonical_unit, error, warns = self._number(amount, "money", unit=unit, field="amount")
            warnings.extend(warns)
            if error:
                issues.append(error)
            else:
                payload.update(amount=value, amount_unit=canonical_unit)
                if value is not None and not 0 <= value <= 1e15:
                    issues.append(_issue("OUT_OF_RANGE", "amount", "关联金额超出允许范围"))
        ratio = self._pick(raw, "ratio", ("ratio", "shareholding_ratio", "guarantee_ratio", "比例"), RecordType.RELATION.value)
        if ratio is not None:
            unit = self._pick(raw, "ratio_unit", ("ratio_unit", "比例单位"), RecordType.RELATION.value)
            value, _, error, warns = self._number(ratio, "ratio_pct", unit=unit, field="ratio")
            warnings.extend(warns)
            if error:
                issues.append(error)
            else:
                payload["ratio"] = value
                if value is not None and not 0 <= value <= 1:
                    issues.append(_issue("OUT_OF_RANGE", "ratio", "关联比例必须在 0..1"))
        external = self._pick(raw, "external_id", COMPANY_FIELDS["external_id"], RecordType.RELATION.value)
        target_key = target.get("credit_code") or _normal_name(target.get("name", ""))
        # 关联两端指向同一企业：担保自担保、投资自投资会让图谱自环，源头隔离而不是写进库。
        # 两侧可能只给了一种标识（一端有信用代码、另一端只给同名），所以比可用标识的交集，
        # 而不是各取一个再比——那样会漏掉「一端代码 + 另一端同名」的自关联。
        source_ids = {
            value
            for value in (company.get("credit_code"), _normal_name(company.get("name", "")))
            if value
        }
        target_ids = {
            value
            for value in (target.get("credit_code"), _normal_name(target.get("name", "")))
            if value
        }
        if source_ids & target_ids:
            issues.append(
                _issue("CROSS_FIELD_CONSTRAINT", "source,target", "关联两端指向同一企业（自关联）")
            )
        external_key = str(external).strip() if external is not None else stable_id("relation", company_key or "unknown", target_key, relation or "unknown", dates["start_date"] or "", length=32)
        return self._finish(source_id, RecordType.RELATION.value, external_key, company_key, payload, raw, observed, issues, warnings)
