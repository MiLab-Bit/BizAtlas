"""指标可信度与 SQLite 并发姿势：落库要如实，别把所有来源都当 0.95。"""
from __future__ import annotations

from bizatlas.contracts.models import DataTier, MetricSource, MetricValue
from bizatlas.data import repo
from bizatlas.data.db import get_connection, init_db
from bizatlas.tenancy.context import tenant_scope


def _metric(name: str, value: float, confidence: float) -> MetricValue:
    return MetricValue(
        name=name,
        value=value,
        tier=DataTier.L2,
        source=MetricSource(type="estimate", ref="test"),
        confidence=confidence,
    )


def test_confidence_roundtrip():
    init_db()
    with tenant_scope("org-conf"):
        co = repo.create_company("可信度公司")
        repo.replace_metrics(co["id"], [_metric("debt_ratio", 0.7, 0.42)])
        rows = repo.load_metrics(co["id"])
    assert len(rows) == 1
    assert rows[0].confidence == 0.42


def test_legacy_rows_without_confidence_are_not_claimed_high():
    """迁移前写入的行没有可信度：读回应是「未知中等」，不能伪装成 0.95。"""
    init_db()
    with tenant_scope("org-legacy-conf"):
        co = repo.create_company("存量公司")
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO financial_metrics (id, company_id, name, value, unit, tier, org_id) "
                "VALUES ('m-legacy-1', ?, 'debt_ratio', 0.5, '', 'L1', 'org-legacy-conf')",
                (co["id"],),
            )
            conn.commit()
        finally:
            conn.close()
        rows = repo.load_metrics(co["id"])
    assert rows and rows[0].confidence == 0.6


def test_sqlite_uses_wal():
    init_db()
    conn = get_connection()
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        busy = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        conn.close()
    assert mode.lower() == "wal"
    assert busy >= 1000
