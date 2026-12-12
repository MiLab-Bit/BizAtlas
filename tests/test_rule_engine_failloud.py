"""规则引擎 fail-loud：配置错要报出来，规则库读不到要标降级。"""
from __future__ import annotations

import pytest
from bizatlas.contracts.models import DataTier, MetricSource, MetricValue
from bizatlas.rules.engine import RuleEngine, load_rules


def _metrics() -> dict[str, MetricValue]:
    return {
        "debt_ratio": MetricValue(
            name="debt_ratio",
            value=0.8,
            tier=DataTier.L1,
            source=MetricSource(type="document", ref="d1"),
        )
    }


def _rule(**cond_overrides) -> dict:
    cond = {"type": "threshold", "metric": "debt_ratio", "op": ">", "value": 0.7}
    cond.update(cond_overrides)
    return {
        "id": "r-1",
        "name": "资产负债率过高",
        "dimension": "solvency",
        "severity": "高",
        "condition": cond,
        "version": "v2026.12",
    }


def test_bad_threshold_does_not_crash_analysis():
    engine = RuleEngine(rules=[_rule(value="abc")])
    hits = engine.match(_metrics())
    assert hits == []
    assert engine.invalid_rules and engine.invalid_rules[0]["rule_id"] == "r-1"
    assert "abc" in engine.invalid_rules[0]["reason"]


def test_bad_op_is_reported():
    engine = RuleEngine(rules=[_rule(op="!!")])
    assert engine.match(_metrics()) == []
    assert "比较符" in engine.invalid_rules[0]["reason"]


def test_percent_threshold_is_parsed():
    engine = RuleEngine(rules=[_rule(value="70%")])
    hits = engine.match(_metrics())
    assert len(hits) == 1


def test_hit_records_rule_version_and_canary():
    rule = _rule()
    rule["canary"] = 1.0
    hits = RuleEngine(rules=[rule]).match(_metrics(), canary_key="co-1")
    assert hits[0].rule_version == "v2026.12"
    assert hits[0].canary == 1.0


def test_db_failure_degrades_but_keeps_file_rules(monkeypatch):
    import bizatlas.rules.store as store

    def boom():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "load_all_rules", boom)
    engine = RuleEngine()
    assert engine.degraded is True
    assert "database is locked" in (engine.load_error or "")
    # 文件规则仍然可用：至少不该变成空规则集而无任何标记（引擎会按指纹去重）
    from bizatlas.rules.engine import dedupe_rules

    assert engine.rules == dedupe_rules(load_rules())
    diag = engine.diagnostics()
    assert diag["degraded"] is True and diag["load_error"]


def test_analysis_result_exposes_rule_diagnostics(monkeypatch):
    import bizatlas.rules.store as store
    from bizatlas.contracts.models import AnalyzeRequest
    from bizatlas.orchestrator.analyze import run_analyze

    monkeypatch.setattr(store, "load_all_rules", lambda: [_rule(value="abc")])
    out = run_analyze(AnalyzeRequest(company_id="risky", intent="gen_report"))
    assert out["rules"]["degraded"] is False
    assert out["rules"]["invalid_rules"][0]["rule_id"] == "r-1"
    assert out["rules_hit"] == 0


@pytest.mark.parametrize("bad", [True, None, {"a": 1}])
def test_non_numeric_threshold_types_reported(bad):
    engine = RuleEngine(rules=[_rule(value=bad)])
    assert engine.match(_metrics()) == []
    assert engine.invalid_rules
