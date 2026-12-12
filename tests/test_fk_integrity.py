"""外键与检索索引的归属一致性。"""
from __future__ import annotations

import sqlite3

import pytest
from bizatlas.data import repo
from bizatlas.data.db import get_connection, init_db
from bizatlas.rag.simple import ensure_fixture_index, index_text
from bizatlas.tenancy.context import tenant_scope


@pytest.fixture(autouse=True)
def _schema():
    init_db()


def test_foreign_keys_are_on_for_every_connection():
    conn = get_connection()
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_orphan_chunk_is_rejected():
    conn = get_connection()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO document_chunks (id, document_id, chunk_index, content) "
                "VALUES ('chk-orphan', 'doc-does-not-exist', 0, 'x')"
            )
    finally:
        conn.close()


def test_index_requires_registered_document():
    with tenant_scope("org-fk"):
        with pytest.raises(ValueError) as info:
            index_text("doc-unregistered", "任意文本")
    assert "未登记" in str(info.value)


def test_fixture_index_is_idempotent_and_registers_document():
    with tenant_scope("org-fk-fix"):
        doc1 = ensure_fixture_index("risky")
        doc2 = ensure_fixture_index("risky")
    assert doc1 == doc2
    with tenant_scope("org-fk-fix"):
        doc = repo.get_document(doc1)
        assert doc is not None
        assert doc["status"] == "fixture"
        assert repo.get_company(doc["company_id"]) is not None
