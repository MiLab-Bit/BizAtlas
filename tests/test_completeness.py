"""资料完整度按核心指标权重核算：凑条数不能换来「数据齐全」。"""
from __future__ import annotations

from bizatlas.contracts.models import DataTier, MetricSource, MetricValue
from bizatlas.risk.score import CORE_METRIC_WEIGHTS, completeness_of, score_risk


def _m(name: str, value: float | None = 1.0) -> MetricValue:
    return MetricValue(
        name=name,
        value=value,
        tier=DataTier.L1,
        source=MetricSource(type="document", ref="d1"),
    )


def test_weights_sum_to_one():
    assert abs(sum(CORE_METRIC_WEIGHTS.values()) - 1.0) < 1e-9


def test_irrelevant_metrics_do_not_count_as_complete():
    noise = [_m(f"无关指标{i}") for i in range(8)]
    assert completeness_of(noise) == 0.0


def test_core_metrics_fill_up():
    core = [_m(name) for name in CORE_METRIC_WEIGHTS]
    assert completeness_of(core) == 1.0


def test_missing_core_metric_costs_its_weight():
    core = [_m(name) for name in CORE_METRIC_WEIGHTS if name != "资产负债率"]
    assert completeness_of(core) == round(1.0 - CORE_METRIC_WEIGHTS["资产负债率"], 2)


def test_null_value_does_not_count():
    metrics = [_m("资产负债率", None)]
    assert completeness_of(metrics) == 0.0


def test_low_completeness_downgrades_to_unrated():
    """数据不足不得给 GREEN：未知 ≠ 安全。"""
    risk = score_risk("co-x", [_m("无关指标1")], hits=[], events={})
    assert risk.quality.completeness < 0.5
    assert risk.grade.value == "UNRATED"
