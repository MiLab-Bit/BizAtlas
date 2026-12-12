from __future__ import annotations

import json

import yaml
from bizatlas.auth.rbac import Role, issue_token
from bizatlas.config import get_settings
from fastapi.testclient import TestClient

from apps.api.app.main import app


def test_bundled_multi_source_api_sync_risk_report_and_verification():
    get_settings.cache_clear()
    with TestClient(app) as client:
        response = client.post("/v1/pipeline/sync", json={"mode": "full", "idempotency_key": "api-demo-full"})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is False  # 样例故意含隔离数据，不能伪装成全成功
        assert body["data"]["summary"]["read_count"] == 21
        assert body["data"]["summary"]["success_count"] == 15
        assert body["data"]["summary"]["quarantined_count"] == 4
        assert body["data"]["summary"]["duplicate_count"] == 2
        runs = body["data"]["runs"]
        assert len(runs) == 7
        assert all(r["stream_done"] for r in runs)

        replay = client.post("/v1/pipeline/sync", json={"mode": "full", "idempotency_key": "api-demo-full"})
        assert replay.status_code == 200
        assert [r["id"] for r in replay.json()["data"]["runs"]] == [r["id"] for r in runs]
        assert all(r.get("idempotent_replay") for r in replay.json()["data"]["runs"])

        sources = client.get("/v1/pipeline/sources")
        assert sources.status_code == 200
        alpha = next(s for s in sources.json()["data"] if s["id"] == "demo_alpha")
        assert len(alpha["streams"]) == 4
        assert all(s["checkpoint"]["watermark"] for s in alpha["streams"])
        assert all(s["state"] == "degraded" for s in alpha["streams"])

        quarantine = client.get("/v1/pipeline/quarantine")
        assert quarantine.status_code == 200
        assert len(quarantine.json()["data"]) == 4
        qid = quarantine.json()["data"][0]["id"]
        retry = client.post(f"/v1/pipeline/quarantine/{qid}/retry")
        assert retry.status_code == 200
        assert retry.json()["data"]["quarantine"]["status"] == "quarantined"
        assert retry.json()["data"]["quarantine"]["attempts"] == 2

        companies = client.get("/v1/companies").json()["data"]
        star = next(c for c in companies if c["name"] == "星桥智能制造股份有限公司")
        detail = client.get(f"/v1/companies/{star['id']}")
        assert detail.status_code == 200
        metrics = {m["name"]: m for m in detail.json()["data"]["metrics"]}
        assert metrics["营业收入"]["value"] == 260_000_000
        assert metrics["资产负债率"]["value"] == 0.435
        assert metrics["产能利用率"]["value"] == 0.81
        assert metrics["营业收入"]["as_of"] == "2025-12-31"

        for run in runs:
            verification = client.get(f"/v1/pipeline/runs/{run['id']}/verify")
            assert verification.status_code == 200
            assert verification.json()["data"]["verified"] is True

        analysis = client.post("/v1/analyze", json={
            "company_id": star["id"], "options": {"skip_polish": True, "include_stress": False},
        })
        assert analysis.status_code == 200, analysis.text
        assert analysis.json()["data"]["metrics_count"] >= 10
        assert analysis.json()["data"]["graph"]["edges"]
        assert analysis.json()["data"]["summary"]["grade"] in {"GREEN", "YELLOW", "ORANGE", "RED", "BLACK", "UNRATED"}

        report = client.post("/v1/reports", json={"company_id": star["id"], "confirm": False})
        assert report.status_code == 200, report.text
        assert report.json()["data"]["report_id"]
        reports = client.get("/v1/reports-list")
        assert reports.status_code == 200
        assert any(r["id"] == report.json()["data"]["report_id"] for r in reports.json()["data"])


def test_api_source_failure_is_recorded_and_other_source_continues(tmp_path, monkeypatch):
    (tmp_path / "good.json").write_text(json.dumps({"company": [{
        "record_id": "good", "name": "API 正常企业", "updated_at": "2026-01-01",
    }]}), encoding="utf-8")
    config = {"sources": [
        {"id": "api-outage", "adapter": "json_file", "path": "missing.json", "max_attempts": 2,
         "backoff_seconds": 0, "datasets": {"company": {}}},
        {"id": "api-good", "adapter": "json_file", "path": "good.json",
         "datasets": {"company": {}}},
        {"id": "api-disabled", "adapter": "json_file", "enabled": False, "path": "none.json",
         "datasets": {"company": {}}},
    ]}
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("BIZATLAS_PIPELINE_CONFIG", str(config_path))
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            response = client.post("/v1/pipeline/sync", json={"mode": "full"})
            assert response.status_code == 200
            data = response.json()["data"]
            assert data["summary"]["error_count"] == 1
            failed = next(r for r in data["runs"] if r["source_id"] == "api-outage")
            good = next(r for r in data["runs"] if r["source_id"] == "api-good")
            assert failed["status"] == "failed" and good["status"] == "succeeded"
            detail = client.get(f"/v1/pipeline/runs/{failed['id']}").json()["data"]
            assert detail["batches"][0]["attempts"] == 2
            assert detail["batches"][0]["error_code"] == "SOURCE_UNAVAILABLE"
            assert client.get("/v1/pipeline/runs?status=failed").json()["data"]
            assert client.get("/v1/pipeline/records?source_id=api-good").json()["data"]
            assert client.get("/v1/pipeline/runs/not-found").status_code == 404
            assert client.post("/v1/pipeline/sync", json={"source_id": "unknown"}).status_code == 404
            assert client.post("/v1/pipeline/sync", json={"source_id": "api-disabled"}).status_code == 409
            assert client.post("/v1/pipeline/sync", json={"mode": "range"}).status_code == 400
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_pipeline_api_auth_rbac_and_cross_tenant_visibility(tmp_path, monkeypatch):
    (tmp_path / "data.json").write_text(json.dumps({"company": [{
        "record_id": "private", "name": "租户私有企业", "updated_at": "2026-01-01",
    }]}), encoding="utf-8")
    config = tmp_path / "sources.yaml"
    config.write_text(yaml.safe_dump({"sources": [{
        "id": "private-source", "adapter": "json_file", "path": "data.json", "datasets": {"company": {}},
    }]}), encoding="utf-8")
    secret = "pipeline-api-secret-" + "x" * 32
    monkeypatch.setenv("BIZATLAS_PIPELINE_CONFIG", str(config))
    monkeypatch.setenv("BIZATLAS_AUTH_DISABLED", "false")
    monkeypatch.setenv("BIZATLAS_AUTH_SECRET", secret)
    monkeypatch.setenv("BIZATLAS_INTEGRITY_SECRET", "pipeline-integrity-" + "x" * 32)
    get_settings.cache_clear()
    viewer = {"Authorization": f"Bearer {issue_token('pipeline-viewer', Role.VIEWER, secret)}"}
    analyst = {"Authorization": f"Bearer {issue_token('pipeline-analyst', Role.ANALYST, secret)}"}
    try:
        with TestClient(app) as client:
            assert client.get("/v1/pipeline/sources").status_code == 401
            assert client.get("/v1/pipeline/sources", headers=viewer).status_code == 200
            assert client.post("/v1/pipeline/sync", json={"mode": "full"}, headers=viewer).status_code == 403
            synced = client.post("/v1/pipeline/sync", json={"mode": "full"}, headers=analyst)
            assert synced.status_code == 200, synced.text
            run_id = synced.json()["data"]["runs"][0]["id"]
            assert client.get(f"/v1/pipeline/runs/{run_id}", headers=analyst).status_code == 200
            # viewer 与 analyst 分属各自个人组织，不能读取对方任务。
            assert client.get(f"/v1/pipeline/runs/{run_id}", headers=viewer).status_code == 404
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
