"""落库核验：store.verify_run 必须回到业务表对账，而不是复述运行计数。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from bizatlas.data.db import get_connection
from bizatlas.pipeline.runner import SyncRunner
from bizatlas.pipeline.sources import SourceSpec
from bizatlas.pipeline.store import PipelineStore

ORG = "org-pipeline-verify"


def make_spec(tmp_path: Path, *, kinds, source_id="vsrc") -> SourceSpec:
    return SourceSpec(
        id=source_id,
        name=source_id,
        adapter="json_file",
        datasets={kind: {} for kind in kinds},
        options={"path": "data.json"},
        base_dir=tmp_path,
        batch_size=1,
        max_attempts=2,
        backoff_seconds=0,
    )


@pytest.fixture
def store(tmp_path, monkeypatch) -> PipelineStore:
    from bizatlas.config import get_settings

    monkeypatch.setenv("BIZATLAS_DB_PATH", str(tmp_path / "verify.sqlite"))
    get_settings.cache_clear()
    result = PipelineStore(tmp_path / "verify.sqlite")
    result.initialize()
    return result


def _write(tmp_path: Path, data) -> None:
    (tmp_path / "data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _sync(store: PipelineStore, tmp_path: Path, kinds: list[str], data) -> dict:
    _write(tmp_path, data)
    spec = make_spec(tmp_path, kinds=kinds)
    return SyncRunner(store).run(spec, kinds[0], org_id=ORG, mode="full")


def test_verify_run_passes_on_clean_write(store, tmp_path):
    run = _sync(
        store,
        tmp_path,
        ["company"],
        {"company": [{"record_id": "c1", "name": "甲公司", "updated_at": "2026-01-01"}]},
    )
    result = store.verify_run(run["id"], ORG)
    assert result["verified"] is True
    assert result["expected_targets"]["companies"] == 1
    assert result["verified_targets"]["companies"] == 1
    assert result["mismatched_targets"] == []


def test_verify_run_detects_missing_target_row(store, tmp_path):
    run = _sync(
        store,
        tmp_path,
        ["company"],
        {"company": [{"record_id": "c1", "name": "甲公司", "updated_at": "2026-01-01"}]},
    )
    conn = get_connection()
    try:
        # 模拟外部把目标行删掉：先关外键，避免台账表反向阻断这个场景
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DELETE FROM companies WHERE org_id=?", (ORG,))
        conn.commit()
    finally:
        conn.close()

    result = store.verify_run(run["id"], ORG)
    assert result["verified"] is False
    assert result["missing_targets"]


def test_verify_run_detects_value_drift(store, tmp_path):
    run = _sync(
        store,
        tmp_path,
        ["financial"],
        {
            "financial": [
                {
                    "record_id": "f1",
                    "company_name": "甲公司",
                    "period": "2025-12-31",
                    "revenue": 100,
                    "updated_at": "2026-02-01",
                }
            ]
        },
    )
    assert store.verify_run(run["id"], ORG)["mismatched_targets"] == []

    conn = get_connection()
    try:
        conn.execute("UPDATE financial_metrics SET value=999 WHERE org_id=?", (ORG,))
        conn.commit()
    finally:
        conn.close()

    result = store.verify_run(run["id"], ORG)
    assert result["verified"] is False
    assert result["missing_targets"] == []
    assert any("值不符" in item["reason"] for item in result["mismatched_targets"])


def test_verify_run_detects_period_drift(store, tmp_path):
    run = _sync(
        store,
        tmp_path,
        ["financial"],
        {
            "financial": [
                {
                    "record_id": "f1",
                    "company_name": "甲公司",
                    "period": "2025-12-31",
                    "revenue": 100,
                    "updated_at": "2026-02-01",
                }
            ]
        },
    )
    conn = get_connection()
    try:
        conn.execute("UPDATE financial_metrics SET as_of='2025-09-30' WHERE org_id=?", (ORG,))
        conn.commit()
    finally:
        conn.close()

    result = store.verify_run(run["id"], ORG)
    assert result["verified"] is False
    assert any("报告期不符" in item["reason"] for item in result["mismatched_targets"])


def test_verify_run_rejects_foreign_org(store, tmp_path):
    run = _sync(
        store,
        tmp_path,
        ["company"],
        {"company": [{"record_id": "c1", "name": "甲公司", "updated_at": "2026-01-01"}]},
    )
    assert store.verify_run(run["id"], "org-other") is None


def test_self_relation_is_quarantined(store, tmp_path):
    """担保自担保、投资自投资属于脏数据：源头隔离，不写进图谱。"""
    run = _sync(
        store,
        tmp_path,
        ["relation"],
        {
            "relation": [
                {
                    "record_id": "r1",
                    "company_name": "甲公司",
                    "target_name": "甲公司",
                    "relation_type": "担保",
                    "start_date": "2025-01-01",
                    "updated_at": "2026-02-02",
                }
            ]
        },
    )
    conn = get_connection()
    try:
        relations = conn.execute(
            "SELECT COUNT(*) AS n FROM entities_relations WHERE org_id=?", (ORG,)
        ).fetchone()["n"]
        quarantined = conn.execute(
            "SELECT errors_json FROM pipeline_quarantine WHERE last_run_id=?", (run["id"],)
        ).fetchall()
    finally:
        conn.close()
    assert relations == 0
    assert quarantined
    assert "自关联" in quarantined[0]["errors_json"]
