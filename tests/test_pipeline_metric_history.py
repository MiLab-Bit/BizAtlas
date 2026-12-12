"""指标版本留痕：覆盖写入之后，上一版必须还能查到，且重复同步不该灌水。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from bizatlas.pipeline.runner import SyncRunner
from bizatlas.pipeline.sources import SourceSpec
from bizatlas.pipeline.store import PipelineStore

ORG = "org-metric-history"


@pytest.fixture
def store(tmp_path, monkeypatch) -> PipelineStore:
    from bizatlas.config import get_settings

    monkeypatch.setenv("BIZATLAS_DB_PATH", str(tmp_path / "history.sqlite"))
    get_settings.cache_clear()
    result = PipelineStore(tmp_path / "history.sqlite")
    result.initialize()
    return result


def _spec(tmp_path: Path) -> SourceSpec:
    return SourceSpec(
        id="hsrc",
        name="hsrc",
        adapter="json_file",
        datasets={"financial": {}},
        options={"path": "data.json"},
        base_dir=tmp_path,
        batch_size=10,
        max_attempts=1,
        backoff_seconds=0,
    )


def _sync(store: PipelineStore, tmp_path: Path, rows: list[dict], *, key: str) -> dict:
    (tmp_path / "data.json").write_text(
        json.dumps({"financial": rows}, ensure_ascii=False), encoding="utf-8"
    )
    return SyncRunner(store).run(
        _spec(tmp_path), "financial", org_id=ORG, mode="full", idempotency_key=key
    )


def _company_id(store: PipelineStore) -> str:
    conn = store._connect()
    try:
        return conn.execute(
            "SELECT id FROM companies WHERE org_id=? LIMIT 1", (ORG,)
        ).fetchone()["id"]
    finally:
        conn.close()


def _row(value: float, *, record_id: str = "f1", period: str = "2025-12-31") -> dict:
    return {
        "record_id": record_id,
        "company_name": "甲公司",
        "period": period,
        "revenue": value,
        "updated_at": "2026-02-01",
    }


def test_first_write_leaves_one_version(store, tmp_path):
    _sync(store, tmp_path, [_row(100)], key="k1")
    history = store.metric_history(ORG, _company_id(store), "营业收入")
    assert [item["value"] for item in history] == [100]
    assert history[0]["run_id"]


def test_overwrite_appends_new_version_and_keeps_old(store, tmp_path):
    _sync(store, tmp_path, [_row(100)], key="k1")
    _sync(store, tmp_path, [_row(260)], key="k2")

    history = store.metric_history(ORG, _company_id(store), "营业收入")
    assert [item["value"] for item in history] == [260, 100]
    assert history[0]["run_id"] != history[1]["run_id"]


def test_repeat_sync_with_same_value_does_not_duplicate(store, tmp_path):
    _sync(store, tmp_path, [_row(100)], key="k1")
    _sync(store, tmp_path, [_row(100)], key="k2")

    history = store.metric_history(ORG, _company_id(store), "营业收入")
    assert len(history) == 1, "同值重复同步不应新增版本"


def test_period_change_is_a_new_version(store, tmp_path):
    _sync(store, tmp_path, [_row(100, period="2025-06-30")], key="k1")
    _sync(store, tmp_path, [_row(100, period="2025-12-31")], key="k2")

    history = store.metric_history(ORG, _company_id(store), "营业收入")
    assert [item["as_of"] for item in history] == ["2025-12-31", "2025-06-30"]


def test_history_is_scoped_by_org(store, tmp_path):
    _sync(store, tmp_path, [_row(100)], key="k1")
    company_id = _company_id(store)
    assert store.metric_history("other-org", company_id, "营业收入") == []
