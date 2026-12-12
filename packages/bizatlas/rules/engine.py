from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

import yaml

from bizatlas.config import get_settings
from bizatlas.contracts.models import MetricValue, RuleHit

logger = logging.getLogger("bizatlas.rules")


def load_rules(rules_dir: str | Path | None = None) -> list[dict[str, Any]]:
    settings = get_settings()
    directory = Path(rules_dir or settings.bizatlas_rules_dir)
    rules: list[dict[str, Any]] = []
    if not directory.exists():
        return rules
    for path in sorted(directory.glob("*.yaml")):
        if path.name.lower() == "readme.md":
            continue
        with path.open(encoding="utf-8") as f:
            data = yaml.safe_load(f)
        if isinstance(data, list):
            rules.extend(data)
        elif isinstance(data, dict) and "rules" in data:
            rules.extend(data["rules"])
    return rules


def _get_metric(metrics: dict[str, MetricValue], name: str) -> MetricValue | None:
    if name in metrics:
        return metrics[name]
    for key, value in metrics.items():
        if key == name or value.name == name:
            return value
    return None


_OPS = {
    "<": lambda a, e: a < e,
    "<=": lambda a, e: a <= e,
    ">": lambda a, e: a > e,
    ">=": lambda a, e: a >= e,
    "==": lambda a, e: a == e,
}


def _as_number(expected: Any) -> float:
    """规则阈值转数字。宁可抛明确错误，也不让整次研判 500 或悄悄算错。"""
    if isinstance(expected, bool):
        raise ValueError(f"阈值不能是布尔值：{expected!r}")
    if isinstance(expected, (int, float)):
        return float(expected)
    if isinstance(expected, str):
        raw = expected.strip()
        try:
            if raw.endswith("%"):
                return float(raw[:-1]) / 100.0
            return float(raw)
        except ValueError as exc:
            raise ValueError(f"阈值不是数字：{expected!r}") from exc
    raise ValueError(f"阈值类型不支持：{type(expected).__name__}")


def _eval_threshold(cond: dict[str, Any], metrics: dict[str, MetricValue]) -> tuple[bool, str]:
    metric_name = str(cond.get("metric", ""))
    op = str(cond.get("op", ""))
    # 先校验规则本身（阈值/比较符），再判断指标是否齐：否则「指标缺失」会掩盖
    # 「规则写错了」，等指标补齐那天才突然报错。
    if op not in _OPS:
        raise ValueError(f"不支持的比较符：{op!r}")
    expected_num = _as_number(cond.get("value"))
    mv = _get_metric(metrics, metric_name)
    if mv is None or mv.value is None:
        return False, f"{metric_name} 缺失，跳过"
    actual = mv.value
    ok = _OPS[op](actual, expected_num)
    explain = f"{metric_name}={actual} {op} {cond.get('value')} → {'命中' if ok else '未命中'}"
    return ok, explain


def _eval_event(cond: dict[str, Any], events: dict[str, Any]) -> tuple[bool, str]:
    flag = str(cond.get("event", ""))
    hit = bool(events.get(flag, False))
    return hit, f"事件 {flag}={'是' if hit else '否'}"


def _canary_value(rule: dict[str, Any]) -> float | None:
    canary = rule.get("canary")
    if canary is None:
        return None
    try:
        return float(canary)
    except (TypeError, ValueError):
        return None


def _canary_pass(rule: dict[str, Any], canary_key: str | None) -> bool:
    """灰度门控：规则可设 canary（0..1）按比例对实体确定性分流。

    - 无 canary 字段或 canary>=1：全量生效。
    - canary<1：按 sha256(canary_key + rule_id) 落在 [0,canary) 的实体才命中。
    - canary_key 为空（未提供实体标识）时退化为全量，避免误伤。
    """
    canary = rule.get("canary")
    if canary is None:
        return True
    try:
        c = float(canary)
    except (TypeError, ValueError):
        return True
    if c >= 1.0:
        return True
    if not canary_key:
        return True
    digest = hashlib.sha256(f"{canary_key}:{rule.get('id')}".encode("utf-8")).hexdigest()
    return (int(digest[:8], 16) / 0xFFFFFFFF) < c


class RuleEngine:
    def __init__(self, rules: list[dict[str, Any]] | None = None) -> None:
        # 诊断信息随引擎走：调用方（研判结果 meta）要能看见「这次规则是不是不完整」
        self.degraded = False
        self.load_error: str | None = None
        self.invalid_rules: list[dict[str, str]] = []
        if rules is not None:
            self.rules = rules
        else:
            try:
                from bizatlas.rules.store import load_all_rules

                self.rules = load_all_rules()
            except Exception as exc:  # noqa: BLE001
                # DB 读失败不能当「没有自定义规则」：文件规则照用，但状态标成降级并留痕
                self.degraded = True
                self.load_error = f"{type(exc).__name__}: {exc}"
                logger.warning("规则库读取失败，降级为文件规则：%s", self.load_error)
                self.rules = load_rules()

    def match(
        self,
        metrics: list[MetricValue] | dict[str, MetricValue],
        events: dict[str, Any] | None = None,
        canary_key: str | None = None,
    ) -> list[RuleHit]:
        events = events or {}
        if isinstance(metrics, list):
            metric_map = {m.name: m for m in metrics}
        else:
            metric_map = metrics

        hits: list[RuleHit] = []
        for rule in self.rules:
            status = str(rule.get("status", "active"))
            if status == "disabled":
                continue
            if not _canary_pass(rule, canary_key):
                continue
            cond = rule.get("condition") or {}
            ctype = str(cond.get("type", "threshold"))
            matched = False
            explain = ""
            used: list[MetricValue] = []

            if ctype == "threshold":
                try:
                    matched, explain = _eval_threshold(cond, metric_map)
                except ValueError as exc:
                    self._mark_invalid(rule, str(exc))
                    continue
                mv = _get_metric(metric_map, str(cond.get("metric", "")))
                if mv:
                    used.append(mv)
            elif ctype == "event":
                matched, explain = _eval_event(cond, events)
            elif ctype == "composite":
                parts = cond.get("all") or []
                results = []
                for part in parts:
                    if part.get("type") == "event":
                        ok, ex = _eval_event(part, events)
                    else:
                        try:
                            ok, ex = _eval_threshold(part, metric_map)
                        except ValueError as err:
                            self._mark_invalid(rule, str(err))
                            ok, ex = False, f"规则配置错误：{err}"
                        mv = _get_metric(metric_map, str(part.get("metric", "")))
                        if mv:
                            used.append(mv)
                    results.append((ok, ex))
                matched = all(r[0] for r in results) if results else False
                explain = " AND ".join(r[1] for r in results)
            else:
                continue

            if not matched:
                continue

            contribute = status != "pilot" and bool(rule.get("contribute_to_score", True))
            hits.append(
                RuleHit(
                    rule_id=str(rule.get("id")),
                    name=str(rule.get("name", rule.get("id"))),
                    dimension=str(rule.get("dimension", "")),
                    severity=str(rule.get("severity", "中")),
                    message=str(rule.get("message") or rule.get("name") or "规则命中"),
                    metrics=used,
                    contribute_to_score=contribute,
                    explain=explain,
                    rule_version=str(rule.get("version") or ""),
                    canary=_canary_value(rule),
                )
            )
        return hits

    def _mark_invalid(self, rule: dict[str, Any], reason: str) -> None:
        rid = str(rule.get("id") or "<no-id>")
        entry = {"rule_id": rid, "reason": reason}
        if entry not in self.invalid_rules:
            self.invalid_rules.append(entry)
        logger.warning("规则 %s 配置无效，已跳过：%s", rid, reason)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "total": len(self.rules),
            "degraded": self.degraded,
            "load_error": self.load_error,
            "invalid_rules": self.invalid_rules,
        }
