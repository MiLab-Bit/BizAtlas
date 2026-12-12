"""企业级事件：真实企业研判必须吃到事件，veto 与事件规则才有意义。"""
from __future__ import annotations

from bizatlas.contracts.models import AnalyzeRequest, DataTier, MetricSource, MetricValue
from bizatlas.data import repo
from bizatlas.data.db import init_db
from bizatlas.orchestrator.analyze import run_analyze
from bizatlas.tenancy.context import tenant_scope


def _core_metrics() -> list[MetricValue]:
    names = ["资产负债率", "流动比率", "速动比率", "利息保障倍数", "ROE"]
    return [
        MetricValue(
            name=n,
            value=0.5,
            tier=DataTier.L1,
            source=MetricSource(type="document", ref="d1"),
        )
        for n in names
    ]


def test_event_roundtrip_and_overwrite():
    init_db()
    with tenant_scope("org-ev"):
        co = repo.create_company("事件公司")
        repo.save_event(co["id"], "失信被执行", True, source="执行信息公开网")
        assert repo.load_events(co["id"]) == {"失信被执行": True}
        # 同事件覆盖写，不叠加多行
        repo.save_event(co["id"], "失信被执行", False, source="更正")
        assert repo.load_events(co["id"]) == {"失信被执行": False}


def test_events_are_tenant_scoped():
    init_db()
    with tenant_scope("org-ev-a"):
        co = repo.create_company("A 事件公司")
        repo.save_event(co["id"], "破产重整", True)
    with tenant_scope("org-ev-b"):
        assert repo.load_events(co["id"]) == {}


def test_analyze_reads_events_and_triggers_veto():
    """失信被执行 → veto 直接判黑，不受“数据不够”降级影响。"""
    init_db()
    with tenant_scope("org-ev-veto"):
        co = repo.create_company("失信公司")
        repo.replace_metrics(co["id"], _core_metrics())
        repo.save_event(co["id"], "失信被执行", True, source="执行信息公开网")

        out = run_analyze(AnalyzeRequest(company_id=co["id"], intent="gen_report", options={"include_llm": False}))

    assert out["risk"]["veto"]["triggered"] is True
    assert "失信" in out["risk"]["veto"]["reason"]
    assert out["risk"]["grade"] == "BLACK"


def test_no_event_means_no_veto():
    init_db()
    with tenant_scope("org-ev-clean"):
        co = repo.create_company("正常公司")
        repo.replace_metrics(co["id"], _core_metrics())
        out = run_analyze(AnalyzeRequest(company_id=co["id"], intent="gen_report"))
    assert out["risk"]["veto"]["triggered"] is False
