from __future__ import annotations

import json
from pathlib import Path

import pytest
from bizatlas.contracts.models import MetricValue
from bizatlas.data import repo
from bizatlas.data.db import get_connection
from bizatlas.kg.graph import build_guarantee_graph
from bizatlas.pipeline.errors import PipelineConflict, RetryableSourceError, SourceError
from bizatlas.pipeline.models import Page, PageRequest
from bizatlas.pipeline.runner import SyncRunner
from bizatlas.pipeline.sources import SourceSpec
from bizatlas.pipeline.store import PipelineStore
from bizatlas.tenancy.context import tenant_scope

ORG = "org-pipeline-test"


def make_spec(tmp_path: Path, *, source_id="source", kinds=None, path="data.json", **options) -> SourceSpec:
    batch_size = int(options.pop("batch_size", 1))
    return SourceSpec(
        id=source_id, name=source_id, adapter="json_file",
        datasets={kind: {} for kind in (kinds or ["company"])},
        options={"path": path, **options}, base_dir=tmp_path,
        batch_size=batch_size, max_attempts=3, backoff_seconds=0.2, max_backoff_seconds=2,
    )


def write_data(tmp_path: Path, data, path="data.json") -> None:
    (tmp_path / path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def company(record_id="c1", name="甲公司", updated="2026-01-01"):
    return {"record_id": record_id, "name": name, "industry": "制造业", "updated_at": updated}


def financial(record_id="f1", value=100, updated="2026-02-01", period="2025-12-31", name="甲公司"):
    return {
        "record_id": record_id, "company_name": name, "period": period,
        "revenue": value, "updated_at": updated,
    }


@pytest.fixture
def store(tmp_path, monkeypatch) -> PipelineStore:
    from bizatlas.config import get_settings

    monkeypatch.setenv("BIZATLAS_DB_PATH", str(tmp_path / "pipeline.sqlite"))
    get_settings.cache_clear()
    result = PipelineStore(tmp_path / "pipeline.sqlite")
    result.initialize()
    return result


def runner(store: PipelineStore) -> SyncRunner:
    return SyncRunner(store, sleep=lambda _: None, random_value=lambda: 0)


def test_full_multi_type_sync_materializes_business_tables_and_verifies(store, tmp_path):
    spec = make_spec(tmp_path, kinds=["company", "financial", "relation"])
    write_data(tmp_path, {
        "company": [company("a", "甲公司"), company("b", "乙公司")],
        "financial": [financial(value="1亿元")],
        "relation": [{
            "record_id": "r1", "company_name": "甲公司", "target_name": "乙公司",
            "relation_type": "担保", "amount": "50万元", "start_date": "2025-01-01",
            "end_date": "2025-12-31", "updated_at": "2026-02-02",
        }],
    })
    result = runner(store).run_many([spec], org_id=ORG, mode="full")
    assert result["summary"]["ok"] is True
    assert result["summary"]["batch_count"] == 4
    records = store.list_records(ORG, record_type="company")
    company_id = next(r["company_id"] for r in records if r["payload"]["name"] == "甲公司")
    metrics = repo.load_metrics(company_id, org_id=ORG)
    assert {m.name: m.value for m in metrics} == {"营业收入": 100_000_000}
    assert metrics[0].as_of.isoformat() == "2025-12-31"
    assert metrics[0].source.ref.startswith("pipeline:source:f1")
    with tenant_scope(ORG):
        graph = build_guarantee_graph(company_id)
    assert len(graph["nodes"]) == 2
    assert graph["edges"][0]["rel"] == "guarantee"
    for run in result["runs"]:
        verification = store.verify_run(run["id"], ORG)
        assert verification["verified"] is True
        assert verification["canonical_records_in_run"] >= 1


def test_fixed_idempotency_key_replays_after_checkpoint_advances(store, tmp_path):
    spec = make_spec(tmp_path)
    write_data(tmp_path, {"company": [company()]})
    first = runner(store).run(spec, "company", org_id=ORG, mode="incremental", idempotency_key="daily")
    second = runner(store).run(spec, "company", org_id=ORG, mode="incremental", idempotency_key="daily")
    assert second["id"] == first["id"]
    assert second["idempotent_replay"] is True
    assert second["read_count"] == 1 and second["duplicate_count"] == 0
    assert len(store.list_runs(ORG)) == 1
    assert len(store.list_records(ORG)) == 1


def test_changed_record_updates_in_place_and_old_version_cannot_regress(store, tmp_path):
    spec = make_spec(tmp_path, kinds=["financial"])
    write_data(tmp_path, {"financial": [financial(value=100, updated="2026-02-01")]})
    first = runner(store).run(spec, "financial", org_id=ORG, mode="full")
    company_id = store.list_records(ORG)[0]["company_id"]
    assert repo.load_metrics(company_id, org_id=ORG)[0].value == 100

    write_data(tmp_path, {"financial": [financial(value=90, updated="2026-01-01")]})
    stale = runner(store).run(spec, "financial", org_id=ORG, mode="full")
    assert stale["stale_count"] == 1 and stale["success_count"] == 0
    assert store.list_records(ORG)[0]["payload"]["metrics"][0]["value"] == 100
    assert repo.load_metrics(company_id, org_id=ORG)[0].value == 100

    write_data(tmp_path, {"financial": [financial(value=120, updated="2026-03-01")]})
    changed = runner(store).run(spec, "financial", org_id=ORG, mode="full")
    assert changed["updated_count"] == 1
    assert repo.load_metrics(company_id, org_id=ORG)[0].value == 120
    conn = store._connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM financial_metrics WHERE org_id=?", (ORG,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM pipeline_record_versions WHERE org_id=?", (ORG,)).fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM pipeline_runs WHERE id=?", (first["id"],)).fetchone()[0] == 1
    finally:
        conn.close()


def test_range_resync_updates_selected_window_without_moving_checkpoint(store, tmp_path):
    spec = make_spec(tmp_path, kinds=["financial"])
    rows = [
        financial("old", 100, "2026-01-01", "2024-12-31"),
        financial("new", 200, "2026-02-01", "2025-12-31"),
    ]
    write_data(tmp_path, {"financial": rows})
    runner(store).run(spec, "financial", org_id=ORG, mode="full")
    before = store.get_checkpoint(ORG, spec.id, "financial")
    rows[0]["revenue"] = 110
    write_data(tmp_path, {"financial": rows})
    ranged = runner(store).run(
        spec, "financial", org_id=ORG, mode="range", start="2026-01-01", end="2026-01-01",
    )
    assert ranged["read_count"] == 1 and ranged["updated_count"] == 1
    after = store.get_checkpoint(ORG, spec.id, "financial")
    assert after["last_run_id"] == before["last_run_id"]
    assert after["watermark"] == before["watermark"]
    assert next(r for r in store.list_records(ORG) if r["external_key"] == "old")["payload"]["metrics"][0]["value"] == 110


def test_range_and_window_validation(store, tmp_path):
    spec = make_spec(tmp_path)
    write_data(tmp_path, {"company": []})
    with pytest.raises(ValueError, match="必须提供"):
        runner(store).run(spec, "company", org_id=ORG, mode="range")
    with pytest.raises(ValueError, match="仅用于"):
        runner(store).run(spec, "company", org_id=ORG, start="2026-01-01", end="2026-01-02")
    with pytest.raises(ValueError, match="不能晚于"):
        runner(store).run(spec, "company", org_id=ORG, mode="range", start="2026-02-01", end="2026-01-01")


class FlakyConnector:
    def __init__(self, failures=2):
        self.failures = failures
        self.calls = 0

    def read_page(self, request: PageRequest) -> Page:
        self.calls += 1
        if self.calls <= self.failures:
            raise RetryableSourceError("temporary timeout")
        return Page([company()], watermark="2026-01-01T00:00:00+00:00")


def test_retry_backoff_and_attempt_history(store, tmp_path):
    spec = make_spec(tmp_path)
    delays = []
    sync = SyncRunner(store, sleep=delays.append, random_value=lambda: 0)
    connector = FlakyConnector()
    run = sync.run(spec, "company", org_id=ORG, connector=connector)
    assert run["status"] == "succeeded"
    assert connector.calls == 3
    assert delays == pytest.approx([0.2, 0.4])
    batch = store.run_detail(run["id"], ORG)["batches"][0]
    assert batch["attempts"] == 3
    assert len(batch["error_history"]) == 2
    assert batch["error_history"][0]["code"] == "SOURCE_UNAVAILABLE"


class FailAfterFirst:
    def read_page(self, request: PageRequest) -> Page:
        if request.cursor is None:
            return Page([company("a", "甲公司")], "next", "2026-01-01")
        raise SourceError("page schema changed")


class SecondPage:
    def read_page(self, request: PageRequest) -> Page:
        assert request.cursor == "next"
        return Page([company("b", "乙公司")], None, "2026-01-02")


def test_failed_second_page_resumes_without_rereading_committed_page(store, tmp_path):
    spec = make_spec(tmp_path)
    sync = runner(store)
    failed = sync.run(spec, "company", org_id=ORG, connector=FailAfterFirst())
    assert failed["status"] == "failed_partial"
    assert failed["read_count"] == 1 and failed["next_cursor"] == "next"
    assert store.run_detail(failed["id"], ORG)["batches"][-1]["error_code"] == "SOURCE_ERROR"
    resumed = sync.run(
        spec, "company", org_id=ORG, connector=SecondPage(), resume_run_id=failed["id"],
    )
    assert resumed["status"] == "succeeded"
    assert resumed["read_count"] == 2 and resumed["success_count"] == 2
    assert resumed["duplicate_count"] == 0
    assert len(store.list_records(ORG)) == 2


class CrashAfterFirst:
    def read_page(self, request: PageRequest) -> Page:
        if request.cursor is None:
            return Page([company("a", "甲公司")], "next", "2026-01-01")
        raise KeyboardInterrupt("simulated process stop")


def test_process_interruption_leaves_resumable_state_and_marks_orphan_batch(store, tmp_path):
    spec = make_spec(tmp_path)
    sync = runner(store)
    with pytest.raises(KeyboardInterrupt):
        sync.run(spec, "company", org_id=ORG, idempotency_key="crash", connector=CrashAfterFirst())
    active = store.list_runs(ORG, status="running")[0]
    assert active["read_count"] == 1 and active["next_cursor"] == "next"
    with pytest.raises(PipelineConflict):
        sync.run(spec, "company", org_id=ORG, connector=SecondPage())
    replay = sync.run(spec, "company", org_id=ORG, idempotency_key="crash", connector=SecondPage())
    assert replay["idempotent_replay"] is True
    resumed = sync.run(
        spec, "company", org_id=ORG, connector=SecondPage(), resume_run_id=active["id"],
    )
    assert resumed["status"] == "succeeded" and resumed["read_count"] == 2
    statuses = [b["status"] for b in store.run_detail(active["id"], ORG)["batches"]]
    assert statuses == ["succeeded", "interrupted", "succeeded"]


def test_one_unavailable_source_does_not_stop_other_sources(store, tmp_path):
    bad = make_spec(tmp_path, source_id="bad", path="missing.json")
    good = make_spec(tmp_path, source_id="good", path="good.json")
    write_data(tmp_path, {"company": [company()]}, "good.json")
    result = runner(store).run_many([bad, good], org_id=ORG, mode="full")
    assert result["summary"]["error_count"] == 1
    bad_run = next(r for r in result["runs"] if r["source_id"] == "bad")
    good_run = next(r for r in result["runs"] if r["source_id"] == "good")
    assert bad_run["status"] == "failed" and bad_run["error_code"] == "SOURCE_UNAVAILABLE"
    assert good_run["status"] == "succeeded"
    assert len(store.list_records(ORG, source_id="good")) == 1
    failed_batch = store.run_detail(bad_run["id"], ORG)["batches"][0]
    assert failed_batch["attempts"] == 3 and failed_batch["error_message"]


def test_conflicting_duplicate_keys_are_quarantined_without_nondeterministic_write(store, tmp_path):
    spec = make_spec(tmp_path, batch_size=10)
    write_data(tmp_path, {"company": [company("same", "甲公司"), company("same", "乙公司")]})
    first = runner(store).run(spec, "company", org_id=ORG, mode="full")
    assert first["quarantined_count"] == 2 and first["success_count"] == 0
    assert store.list_records(ORG) == []
    quarantined = store.list_quarantine(ORG)
    assert len(quarantined) == 2
    assert all(any(i["code"] == "DUPLICATE_CONFLICT" for i in q["errors"]) for q in quarantined)
    second = runner(store).run(spec, "company", org_id=ORG, mode="full")
    assert second["duplicate_count"] == 2 and second["quarantined_count"] == 2
    assert len(store.list_quarantine(ORG)) == 2


def test_quarantine_retry_uses_updated_mapping_and_preserves_audit(store, tmp_path):
    spec = make_spec(tmp_path)
    write_data(tmp_path, {"company": [{
        "record_id": "fix-me", "custom_title": "修复企业", "updated_at": "2026-01-01",
    }]})
    failed = runner(store).run(spec, "company", org_id=ORG, mode="full")
    quarantine = store.list_quarantine(ORG)[0]
    assert quarantine["status"] == "quarantined"
    fixed_spec = make_spec(tmp_path, field_map={"company": {"name": "custom_title"}})
    repair = runner(store).retry_quarantine(quarantine["id"], org_id=ORG, spec=fixed_spec)
    assert repair["status"] == "succeeded"
    resolved = store.get_quarantine(quarantine["id"], ORG)
    assert resolved["status"] == "resolved" and resolved["resolved_run_id"] == repair["id"]
    assert resolved["first_run_id"] == failed["id"]
    assert store.list_records(ORG)[0]["payload"]["name"] == "修复企业"
    assert store.get_quarantine(quarantine["id"], "another-org") is None


def test_pipeline_preserves_existing_metrics_and_rejects_ambiguous_company(store, tmp_path):
    existing = repo.create_company("甲公司", org_id=ORG)
    repo.replace_metrics(existing["id"], [MetricValue(name="客户集中度", value=0.2)], org_id=ORG)
    spec = make_spec(tmp_path, kinds=["financial"])
    write_data(tmp_path, {"financial": [financial(value=100)]})
    run = runner(store).run(spec, "financial", org_id=ORG, mode="full")
    assert run["status"] == "succeeded"
    assert {m.name for m in repo.load_metrics(existing["id"], org_id=ORG)} == {"客户集中度", "营业收入"}

    repo.create_company("同名企业", org_id=ORG)
    repo.create_company("同名企业", org_id=ORG)
    write_data(tmp_path, {"financial": [financial("ambiguous", 100, name="同名企业")]})
    ambiguous = runner(store).run(spec, "financial", org_id=ORG, mode="full")
    assert ambiguous["quarantined_count"] == 1
    assert "AMBIGUOUS_COMPANY" in {
        issue["code"] for q in store.list_quarantine(ORG) for issue in q["errors"]
    }


def test_target_verification_detects_deleted_business_row(store, tmp_path):
    spec = make_spec(tmp_path, kinds=["financial"])
    write_data(tmp_path, {"financial": [financial()]})
    run = runner(store).run(spec, "financial", org_id=ORG, mode="full")
    assert store.verify_run(run["id"], ORG)["verified"] is True
    conn = get_connection(store.db_path)
    try:
        conn.execute("DELETE FROM financial_metrics WHERE org_id=?", (ORG,))
        conn.commit()
    finally:
        conn.close()
    verification = store.verify_run(run["id"], ORG)
    assert verification["verified"] is False
    assert verification["missing_targets"][0]["table"] == "financial_metrics"


def test_empty_incremental_page_preserves_watermark(store, tmp_path):
    spec = make_spec(tmp_path)
    write_data(tmp_path, {"company": [company()]})
    sync = runner(store)
    sync.run(spec, "company", org_id=ORG, mode="full")
    before = store.get_checkpoint(ORG, spec.id, "company")

    class EmptyPage:
        def read_page(self, request):
            assert request.since == before["watermark"]
            return Page([], None, None)

    run = sync.run(spec, "company", org_id=ORG, mode="incremental", connector=EmptyPage())
    after = store.get_checkpoint(ORG, spec.id, "company")
    assert run["status"] == "succeeded" and run["read_count"] == 0
    assert after["watermark"] == before["watermark"]


def test_invalid_window_text_is_rejected_before_any_source_runs(store, tmp_path):
    spec = make_spec(tmp_path)
    result = runner(store)
    with pytest.raises(ValueError, match="合法日期"):
        result.run_many([spec], org_id=ORG, mode="range", start="bad", end="2026-01-01")
    assert store.list_runs(ORG) == []


def test_monitoring_filters_and_tenant_isolation(store, tmp_path):
    spec = make_spec(tmp_path)
    write_data(tmp_path, {"company": [company()]})
    run = runner(store).run(spec, "company", org_id=ORG, mode="full")
    assert store.get_run(run["id"], "other-org") is None
    assert store.list_runs("other-org") == []
    assert store.list_records(ORG, record_type="financial") == []
    assert store.list_runs(ORG, source_id=spec.id, status="succeeded")[0]["id"] == run["id"]
    state = store.source_status(ORG, [spec.id])[0]
    assert state["state"] == "healthy" and state["checkpoint"]["watermark"]
