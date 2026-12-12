"""规则去重与排序：同一「指标+比较符+阈值」只能有一条，且 pilot 不得挤占 Top 风险点。

线上真实故障：NL 编译器用 `hash(str)` 生成规则 id，Python 每进程随机化哈希种子，
同一句「商誉占比 > 0.25」每编译一次就是一条新 id 的规则，库与 yaml 里堆到三条；
加上 Top5 按规则文件顺序截取，权威规则 R1001 被挤出报告。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from bizatlas.risk.score import rank_hits
from bizatlas.rules.engine import RuleEngine, dedupe_rules, rule_fingerprint
from bizatlas.rules.nl_compiler import compile_rule_from_nl as compile_rule
from bizatlas.rules.store import load_all_rules, save_pilot_rule


def _rule(rid: str, *, status: str = "pilot", value: float = 0.25, severity: str = "中", **kw):
    return {
        "id": rid,
        "name": kw.get("name", rid),
        "dimension": "财务",
        "severity": severity,
        "status": status,
        "contribute_to_score": status != "pilot",
        "condition": {"type": "threshold", "metric": "商誉占比", "op": ">", "value": value},
        "message": kw.get("message", f"{rid} 命中"),
    }


def _metrics(value: float):
    from bizatlas.contracts.models import DataTier, MetricValue

    return {"商誉占比": MetricValue(name="商誉占比", value=value, tier=DataTier.L2)}


def test_same_condition_collapses_to_one_hit():
    engine = RuleEngine([_rule("P1"), _rule("P2"), _rule("A1", status="active")])
    hits = engine.match(_metrics(0.4))
    assert len(engine.rules) == 1
    # 保留已确认的那条，而不是先出现的 pilot
    assert engine.rules[0]["id"] == "A1"
    assert len(hits) == 1


def test_disabled_duplicate_suppresses_the_group():
    engine = RuleEngine([_rule("A1", status="active"), _rule("P1", status="disabled")])
    assert engine.rules[0]["id"] == "P1"
    assert engine.match(_metrics(0.4)) == []


def test_different_threshold_or_op_is_not_merged():
    rules = [_rule("A1", value=0.25), _rule("A2", value=0.3)]
    assert len(dedupe_rules(rules)) == 2
    rules = [_rule("A1"), {**_rule("A3"), "condition": {"type": "threshold", "metric": "商誉占比", "op": ">=", "value": 0.25}}]
    assert len(dedupe_rules(rules)) == 2


def test_fingerprint_normalizes_numeric_spellings():
    a = _rule("A1", value=0.25)
    b = {**_rule("A2"), "condition": {"type": "threshold", "metric": "商誉占比", "op": ">", "value": "25%"}}
    assert rule_fingerprint(a) == rule_fingerprint(b)


def test_fingerprint_distinguishes_event_and_composite():
    event = {"condition": {"type": "event", "event": "失信被执行人"}}
    comp = {"condition": {"type": "composite", "all": [{"type": "event", "event": "失信被执行人"}]}}
    assert rule_fingerprint(event) != rule_fingerprint(comp)


def test_compiled_rule_id_is_stable_across_processes():
    """hash(str) 每进程随机化——必须在不同 PYTHONHASHSEED 下算出同一个 id。"""
    script = (
        "from bizatlas.rules.nl_compiler import compile_rule_from_nl;"
        "print(compile_rule_from_nl('商誉占比超过 25% 就预警')['id'])"
    )
    root = Path(__file__).resolve().parents[1]
    ids = set()
    for seed in ("0", "1", "12345"):
        env = {
            "PYTHONHASHSEED": seed,
            "PYTHONPATH": str(root / "packages"),
            "PATH": "/usr/bin:/bin",
            "BIZATLAS_AUTH_DISABLED": "true",
        }
        out = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True
        )
        ids.add(out.stdout.strip())
    assert len(ids) == 1, f"不同进程生成了不同 id：{ids}"


def test_compile_and_save_is_idempotent(tmp_path, monkeypatch):
    """同一句描述连存三次，规则库里只应有一条。"""
    monkeypatch.setenv("BIZATLAS_RULES_DIR", str(tmp_path / "rules"))
    from bizatlas.config import get_settings
    from bizatlas.data.db import init_db

    get_settings.cache_clear()
    init_db()
    try:
        for _ in range(3):
            save_pilot_rule(compile_rule("商誉占比超过 25% 就预警"))
        import yaml

        data = yaml.safe_load((tmp_path / "rules" / "custom_pilot.yaml").read_text(encoding="utf-8"))
        same = [
            r for r in data["rules"]
            if rule_fingerprint(r) == rule_fingerprint(compile_rule("商誉占比超过 25% 就预警"))
        ]
        assert len(same) == 1
        assert len([r for r in load_all_rules() if rule_fingerprint(r) == rule_fingerprint(same[0])]) == 1
    finally:
        get_settings.cache_clear()


def test_confirmed_hits_rank_before_pilot_hits():
    """pilot 高严重度不得排在已确认中严重度之前（pilot 未计分）。"""
    confirmed = {"rule_id": "R1", "severity": "中", "contribute_to_score": True}
    pilot = {"rule_id": "P1", "severity": "高", "contribute_to_score": False}
    ordered = rank_hits([pilot, confirmed])
    assert [h["rule_id"] for h in ordered] == ["R1", "P1"]


def test_top_risks_excludes_duplicate_pilot_noise():
    """整链跑一遍：risky fixture 的 Top5 必须是已确认规则，且无重复文案。"""
    from bizatlas.contracts.models import AnalyzeRequest
    from bizatlas.data.db import init_db
    from bizatlas.orchestrator.analyze import run_analyze
    from bizatlas.tenancy.context import tenant_scope

    init_db()
    with tenant_scope("org-legacy"):
        result = run_analyze(
            AnalyzeRequest(
                company_id="risky",
                intent="analyze_risk",
                template_id="risk_onepager",
                options={"include_stress": False},
            )
        )
    tops = result["onepager"]["top_risks"]
    messages = [t["message"] for t in tops]
    assert len(messages) == len(set(messages)), f"Top 风险点出现重复文案：{messages}"
    assert all(t["rule_id"].startswith("R") for t in tops), f"pilot 规则挤进 Top5：{tops}"
