"""多租户（Org）隔离：跨组织读写必须互相不可见。

覆盖两类回归：
1. 数据层：repo 的读写必须由当前租户驱动，缺上下文直接报错（不允许退化成全表）。
2. 接口层：A 建的企业，B 列表看不到、按 id 取 404、上传覆盖 404（不能清空别人数据）。
"""
from __future__ import annotations

import pytest
from bizatlas.auth.rbac import Role, issue_token
from bizatlas.contracts.models import DataTier, MetricSource, MetricValue
from bizatlas.data import repo
from bizatlas.tenancy.context import (
    TenantContextMissing,
    current_org_id,
    reset_tenant,
    tenant_scope,
)
from bizatlas.tenancy.store import ensure_personal_org, primary_org_for


@pytest.fixture(autouse=True)
def _schema():
    """独立跑本文件时也要有业务表（含 orgs / org_members）。"""
    from bizatlas.data.db import init_db

    init_db()


def _metric(name: str, value: float) -> MetricValue:
    return MetricValue(
        name=name,
        value=value,
        unit="",
        tier=DataTier.L1,
        source=MetricSource(type="estimate", ref="test"),
        evidence_refs=[],
        confidence=0.9,
    )


def test_repo_requires_tenant_context():
    """无租户上下文时必须报错，而不是返回全表。"""
    from bizatlas.tenancy.context import _org_id

    token = _org_id.set(None)  # 显式清空（conftest 默认租户不算）
    try:
        with pytest.raises(TenantContextMissing):
            repo.list_companies()
        with pytest.raises(TenantContextMissing):
            repo.create_company("X")
    finally:
        reset_tenant(token)


def test_company_is_isolated_between_orgs():
    with tenant_scope("org-a"):
        a = repo.create_company("A 公司", "制造")
    with tenant_scope("org-b"):
        b = repo.create_company("B 公司", "零售")

    with tenant_scope("org-a"):
        ids = [c["id"] for c in repo.list_companies()]
        assert a["id"] in ids and b["id"] not in ids
        assert repo.get_company(b["id"]) is None
    with tenant_scope("org-b"):
        assert repo.get_company(a["id"]) is None
        assert [c["id"] for c in repo.list_companies()] == [b["id"]]


def test_metrics_replace_cannot_cross_tenants():
    with tenant_scope("org-a"):
        a = repo.create_company("A 公司")
        repo.replace_metrics(a["id"], [_metric("debt_ratio", 0.42)])
        assert len(repo.load_metrics(a["id"])) == 1

    # B 用 A 的 company_id 写：只落在 B 自己的租户行上，A 的数据原封不动
    with tenant_scope("org-b"):
        repo.replace_metrics(a["id"], [_metric("debt_ratio", 0.99)])
        own = repo.load_metrics(a["id"])
        assert len(own) == 1 and own[0].value == 0.99

    with tenant_scope("org-a"):
        metrics = repo.load_metrics(a["id"])
        assert len(metrics) == 1 and metrics[0].value == 0.42


def test_reports_are_isolated():
    with tenant_scope("org-a"):
        a = repo.create_company("A 公司")
        rid = repo.save_report(a["id"], "risk_onepager", {"grade": "GREEN"})
        assert repo.get_report(rid) is not None
        assert [r["id"] for r in repo.list_reports()] == [rid]

    with tenant_scope("org-b"):
        assert repo.get_report(rid) is None
        assert repo.list_reports() == []


def test_workflows_are_isolated():
    with tenant_scope("org-a"):
        a = repo.create_company("A 公司")
        wid = repo.save_workflow("due_diligence", a["id"], "checklist", {"k": 1})
        assert repo.get_workflow(wid) is not None

    with tenant_scope("org-b"):
        assert repo.get_workflow(wid) is None
        assert repo.list_workflows() == []


def test_personal_org_is_created_per_user():
    org1 = ensure_personal_org("user-1", "一号")
    org2 = ensure_personal_org("user-2", "二号")
    assert org1 != org2
    assert primary_org_for("user-1") == org1
    assert primary_org_for("user-2") == org2
    # 幂等
    assert ensure_personal_org("user-1") == org1


def test_api_isolates_two_registered_users(monkeypatch):
    from bizatlas.config import get_settings
    from fastapi.testclient import TestClient

    from apps.api.app.main import app

    secret = "tenancy-test-secret-" + "0" * 32
    monkeypatch.setenv("BIZATLAS_AUTH_DISABLED", "false")
    monkeypatch.setenv("BIZATLAS_AUTH_SECRET", secret)
    monkeypatch.setenv("BIZATLAS_INTEGRITY_SECRET", "tenancy-integrity-" + "0" * 32)
    get_settings.cache_clear()

    try:
        with TestClient(app) as client:
            u1 = client.post(
                "/v1/auth/register",
                json={"email": "org-a@example.com", "password": "Passw0rd!123"},
            ).json()["data"]["user"]
            u2 = client.post(
                "/v1/auth/register",
                json={"email": "org-b@example.com", "password": "Passw0rd!123"},
            ).json()["data"]["user"]

            h1 = {"Authorization": f"Bearer {issue_token(u1['user_id'], Role.ANALYST, secret)}"}
            h2 = {"Authorization": f"Bearer {issue_token(u2['user_id'], Role.ANALYST, secret)}"}

            created = client.post("/v1/companies", json={"name": "A 的企业"}, headers=h1)
            assert created.status_code == 200
            cid = created.json()["data"]["id"]

            # B 看不到、也拿不到
            assert client.get("/v1/companies", headers=h2).json()["data"] == []
            assert client.get(f"/v1/companies/{cid}", headers=h2).status_code == 404
            # B 用 A 的 id 上传 → 404（不能覆盖）
            resp = client.post(
                f"/v1/companies/{cid}/documents",
                files={"file": ("m.csv", b"name,value\ndebt_ratio,0.9\n", "text/csv")},
                headers=h2,
            )
            assert resp.status_code == 404

            # A 自己仍然看得见
            assert [c["id"] for c in client.get("/v1/companies", headers=h1).json()["data"]] == [cid]
    finally:
        monkeypatch.delenv("BIZATLAS_AUTH_DISABLED", raising=False)
        monkeypatch.delenv("BIZATLAS_AUTH_SECRET", raising=False)
        monkeypatch.delenv("BIZATLAS_INTEGRITY_SECRET", raising=False)
        get_settings.cache_clear()


def test_current_org_id_reflects_scope():
    with tenant_scope("org-x"):
        assert current_org_id() == "org-x"
