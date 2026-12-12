"""Codex review 指出的四类缺陷的回归测试。

对应 PR #96/#97/#99 的行内意见：目标台账跨运行归属、空报告期/空端点被放过、
自关联跨标识漏判、直接否定与区间时间丢失、实体名被连接词截断。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from bizatlas.config import get_settings
from bizatlas.facts import Config, extract_facts, extract_with_audit
from bizatlas.facts.events import to_company_events
from bizatlas.pipeline.normalization import RecordNormalizer
from bizatlas.pipeline.runner import SyncRunner
from bizatlas.pipeline.sources import SourceSpec
from bizatlas.pipeline.store import PipelineStore

ORG = "org-review-regressions"


# ---------------------------------------------------------------- 管道与核验


@pytest.fixture
def store(tmp_path, monkeypatch) -> PipelineStore:
    monkeypatch.setenv("BIZATLAS_DB_PATH", str(tmp_path / "regress.sqlite"))
    get_settings.cache_clear()
    result = PipelineStore(tmp_path / "regress.sqlite")
    result.initialize()
    return result


def _spec(tmp_path: Path, kind: str) -> SourceSpec:
    return SourceSpec(
        id="reg",
        name="reg",
        adapter="json_file",
        datasets={kind: {}},
        options={"path": "data.json"},
        base_dir=tmp_path,
        batch_size=10,
        max_attempts=1,
        backoff_seconds=0,
    )


def _sync(store: PipelineStore, tmp_path: Path, kind: str, rows: list[dict]) -> dict:
    (tmp_path / "data.json").write_text(
        json.dumps({kind: rows}, ensure_ascii=False), encoding="utf-8"
    )
    return SyncRunner(store).run(_spec(tmp_path, kind), kind, org_id=ORG, mode="full")


def _financial(value: float) -> list[dict]:
    return [
        {
            "record_id": "f1",
            "company_name": "甲公司",
            "period": "2025-12-31",
            "revenue": value,
            "updated_at": "2026-02-01",
        }
    ]


def test_later_run_verifies_its_own_targets(store, tmp_path):
    """后续运行更新同一记录时，目标台账必须记在本运行名下，否则核验等于没查。"""
    _sync(store, tmp_path, "financial", _financial(100))
    second = _sync(store, tmp_path, "financial", _financial(260))

    result = store.verify_run(second["id"], ORG)
    assert result["expected_targets"]["financial_metrics"] == 1
    assert result["verified_targets"]["financial_metrics"] == 1
    assert result["verified"] is True

    conn = store._connect()
    try:
        conn.execute("UPDATE financial_metrics SET value=1 WHERE org_id=?", (ORG,))
        conn.commit()
    finally:
        conn.close()

    drifted = store.verify_run(second["id"], ORG)
    assert drifted["verified"] is False, "值被改后，本运行必须报漂移而不是放行"


def test_null_period_counts_as_drift(store, tmp_path):
    run = _sync(store, tmp_path, "financial", _financial(100))
    conn = store._connect()
    try:
        conn.execute("UPDATE financial_metrics SET as_of=NULL WHERE org_id=?", (ORG,))
        conn.commit()
    finally:
        conn.close()

    result = store.verify_run(run["id"], ORG)
    assert result["verified"] is False
    assert any("报告期" in item["reason"] for item in result["mismatched_targets"])


def test_null_relation_endpoint_counts_as_drift(store, tmp_path):
    run = _sync(
        store,
        tmp_path,
        "relation",
        [
            {
                "record_id": "r1",
                "company_name": "甲公司",
                "target_name": "乙公司",
                "relation_type": "保证",
                "start_date": "2025-01-01",
                "updated_at": "2026-02-01",
            }
        ],
    )
    conn = store._connect()
    try:
        conn.execute("UPDATE entities_relations SET src=NULL WHERE org_id=?", (ORG,))
        conn.commit()
    finally:
        conn.close()

    result = store.verify_run(run["id"], ORG)
    assert result["verified"] is False
    assert any("src" in item["reason"] for item in result["mismatched_targets"])


def test_self_relation_is_quarantined_across_identifiers():
    """一端有信用代码、另一端只给同名，也要认出是同一家企业。"""
    normalizer = RecordNormalizer()
    record = normalizer.normalize(
        "reg",
        "relation",
        {
            "record_id": "r1",
            "company_name": "远大与新材料股份有限公司",
            "company_credit_code": "91310000MA1FL0XX0A",
            "target_name": "远大与新材料股份有限公司",
            "relation_type": "保证",
            "start_date": "2025-01-01",
        },
    )
    codes = {issue.code for issue in record.issues}
    assert "CROSS_FIELD_CONSTRAINT" in codes


# ---------------------------------------------------------------- 风险事实


NEGATION_DOCS = {
    "penalty_denied": "经查，截至本公告日，甲方实业股份有限公司未被处罚，亦未收到任何行政处罚决定书。",
    "investigation_denied": "说明：乙方实业股份有限公司未立案调查，此前报道不实。",
    "penalty_by_violation": "丙方科技有限公司因未按规定披露信息，被中国证监会处以60万元罚款。",
}


def test_direct_negation_suppresses_fact():
    doc = {"id": "n1", "title": "澄清公告", "text": NEGATION_DOCS["penalty_denied"]}
    assert extract_facts(doc) == []
    audit = extract_with_audit(doc)
    assert any(
        "explicit_negation" in (candidate.get("review_reasons") or [])
        for candidate in audit["candidates"]
    )


def test_negated_investigation_suppresses_fact():
    doc = {"id": "n2", "title": "澄清公告", "text": NEGATION_DOCS["investigation_denied"]}
    assert extract_facts(doc) == []


def test_violation_phrase_is_not_mistaken_for_negation():
    """「因未按规定…被处罚」含「未」但事实成立，不能被否定门控误杀。"""
    doc = {"id": "n3", "title": "处罚决定", "text": NEGATION_DOCS["penalty_by_violation"]}
    facts = extract_facts(doc, Config())
    assert facts, "否定词出现在原因状语里，不应抑制处罚事实"


def test_company_name_with_conjunction_is_preserved():
    text = "经查，远大与新材料股份有限公司持有的股权自2024年3月1日至2026年2月28日被司法冻结。"
    facts = extract_facts({"id": "n4", "title": "冻结公告", "text": text})
    assert [fact.subject for fact in facts] == ["远大与新材料股份有限公司"]


def test_range_time_keeps_both_endpoints():
    text = "经查，远大与新材料股份有限公司持有的股权自2024年3月1日至2026年2月28日被司法冻结。"
    facts = extract_facts({"id": "n5", "title": "冻结公告", "text": text})
    assert facts[0].event_time == "2024-03-01"
    assert facts[0].event_time_end == "2026-02-28"
    assert facts[0].precision == "range"

    rows = to_company_events(facts, "远大与新材料股份有限公司")
    assert rows[0]["as_of"] == "2024-03-01"
    assert rows[0]["as_of_end"] == "2026-02-28"


def test_verify_batches_target_lookups_beyond_one_chunk(store, tmp_path):
    """目标数超过单次 IN 分块（500）时，存在性判断不能漏。"""
    rows = [
        {"record_id": f"c{i}", "name": f"示例{i:03d}有限公司", "updated_at": "2026-01-01"}
        for i in range(600)
    ]
    run = _sync(store, tmp_path, "company", rows)

    result = store.verify_run(run["id"], ORG)
    assert result["expected_targets"]["companies"] == 600
    assert result["verified_targets"]["companies"] == 600
    assert result["missing_targets"] == []
    assert result["verified"] is True


def test_retry_that_still_fails_keeps_record_quarantined(store, tmp_path):
    """重试只是把记录重新过一遍：仍不合格就必须保持隔离，不能被标成已解决。"""
    bad = [
        {
            "record_id": "r1",
            "company_name": "甲公司",
            "target_name": "乙公司",
            "relation_type": "神秘关系",
            "start_date": "2025-01-01",
            "updated_at": "2026-02-01",
        }
    ]
    _sync(store, tmp_path, "relation", bad)
    open_rows = store.list_quarantine(ORG, status="quarantined")
    assert len(open_rows) == 1

    run = SyncRunner(store).retry_quarantine(
        open_rows[0]["id"], org_id=ORG, spec=_spec(tmp_path, "relation")
    )
    assert run["status"] != "succeeded", "仍有隔离项时运行不能算成功"

    still = store.list_quarantine(ORG, status="quarantined")
    assert len(still) == 1, "仍不合格的记录必须留隔离队列"
    assert still[0]["attempts"] >= 2
    assert store.list_quarantine(ORG, status="resolved") == []
