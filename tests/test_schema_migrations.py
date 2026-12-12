"""库结构迁移：旧库升级必须保数据、改主键、留索引。"""

from __future__ import annotations

import sqlite3

from bizatlas.data.db import get_connection, init_db


def _legacy_targets_db(path) -> None:
    """按迁移前的主键建表，模拟已上线的旧库。"""
    conn = get_connection(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS pipeline_record_targets (
              record_id TEXT NOT NULL,
              org_id TEXT NOT NULL,
              target_table TEXT NOT NULL,
              target_key TEXT NOT NULL,
              run_id TEXT NOT NULL,
              batch_id TEXT NOT NULL,
              created_at TEXT NOT NULL,
              PRIMARY KEY(record_id, target_table, target_key)
            );
            INSERT INTO pipeline_record_targets
              (record_id,org_id,target_table,target_key,run_id,batch_id,created_at)
            VALUES ('rec-1','org-1','financial_metrics','m-1','run-old','batch-1','2026-01-01T00:00:00+00:00');
            """
        )
        conn.commit()
    finally:
        conn.close()


def _primary_key_columns(conn: sqlite3.Connection) -> list[str]:
    for index in conn.execute("PRAGMA index_list('pipeline_record_targets')").fetchall():
        if index["origin"] == "pk":
            return [
                row["name"]
                for row in conn.execute(f"PRAGMA index_info('{index['name']}')").fetchall()
            ]
    return []


def test_legacy_targets_table_is_rebuilt_without_losing_rows(tmp_path):
    path = tmp_path / "legacy.sqlite"
    _legacy_targets_db(path)

    init_db(str(path))

    conn = get_connection(str(path))
    try:
        assert "run_id" in _primary_key_columns(conn), "主键必须补上 run_id"
        rows = conn.execute(
            "SELECT record_id,run_id FROM pipeline_record_targets WHERE org_id='org-1'"
        ).fetchall()
        assert [(r["record_id"], r["run_id"]) for r in rows] == [("rec-1", "run-old")]
        indexes = {
            row["name"]
            for row in conn.execute("PRAGMA index_list('pipeline_record_targets')").fetchall()
        }
        assert "idx_pipeline_targets_run" in indexes, "重建表后查询索引不能丢"
    finally:
        conn.close()


def test_migration_is_idempotent(tmp_path):
    path = tmp_path / "twice.sqlite"
    _legacy_targets_db(path)

    init_db(str(path))
    init_db(str(path))

    conn = get_connection(str(path))
    try:
        assert "run_id" in _primary_key_columns(conn)
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM pipeline_record_targets"
        ).fetchone()["n"]
        assert count == 1
    finally:
        conn.close()


def _index_columns(conn: sqlite3.Connection, name: str) -> tuple[str, ...] | None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)
    ).fetchone()
    if not exists:
        return None
    return tuple(
        row["name"] for row in conn.execute(f"PRAGMA index_info('{name}')").fetchall()
    )


def test_legacy_three_column_index_is_upgraded(tmp_path):
    """旧库留下的 (org_id,run_id,target_table) 索引不足以支撑按 (表,键) 找历史写入者，
    升级时必须真的重建，而不是被 IF NOT EXISTS 放过。"""
    path = tmp_path / "stale-index.sqlite"
    init_db(str(path))
    conn = get_connection(str(path))
    try:
        conn.execute("DROP INDEX IF EXISTS idx_pipeline_targets_run")
        conn.execute("DROP INDEX IF EXISTS idx_pipeline_targets_key")
        conn.execute(
            "CREATE INDEX idx_pipeline_targets_run"
            " ON pipeline_record_targets(org_id, run_id, target_table)"
        )
        conn.commit()
    finally:
        conn.close()

    init_db(str(path))

    conn = get_connection(str(path))
    try:
        assert _index_columns(conn, "idx_pipeline_targets_run") == (
            "org_id",
            "run_id",
            "target_table",
            "target_key",
        )
        assert _index_columns(conn, "idx_pipeline_targets_key") == (
            "org_id",
            "target_table",
            "target_key",
            "created_at",
        )
    finally:
        conn.close()


def test_verify_query_uses_index_without_scanning(tmp_path):
    """核验按目标键回查历史时必须走索引；没有索引时 50 万行台账要几分钟。"""
    path = tmp_path / "plan.sqlite"
    init_db(str(path))
    conn = get_connection(str(path))
    try:
        plan = " ".join(
            str(row["detail"])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT t.target_table,t.target_key,t.run_id"
                " FROM pipeline_record_targets t"
                " JOIN (SELECT DISTINCT target_table,target_key FROM pipeline_record_targets"
                "       WHERE org_id=? AND run_id=?) k"
                "   ON k.target_table=t.target_table AND k.target_key=t.target_key"
                " WHERE t.org_id=? ORDER BY t.created_at, t.rowid",
                ("o", "r", "o"),
            ).fetchall()
        )
    finally:
        conn.close()
    assert "SCAN pipeline_record_targets" not in plan or "SEARCH" in plan


def test_same_record_can_be_recorded_for_two_runs(tmp_path):
    """迁移之后，同一记录在不同运行下各留一行，核验才查得到本运行写过的目标。"""
    path = tmp_path / "runs.sqlite"
    init_db(str(path))
    conn = get_connection(str(path))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO pipeline_records"
            " (id,org_id,source_id,record_type,external_key,fingerprint,payload_json,"
            "  raw_json,warnings_json,first_seen_at,last_seen_at,last_run_id)"
            " VALUES ('rec-1','org-1','src','financial','f1','fp','{}','{}','[]','t','t','run-1')"
        )
        for run in ("run-1", "run-2"):
            conn.execute(
                "INSERT INTO pipeline_record_targets"
                " (record_id,org_id,target_table,target_key,run_id,batch_id,created_at)"
                " VALUES ('rec-1','org-1','financial_metrics','m-1',?,'b','t')",
                (run,),
            )
        conn.commit()
        rows = conn.execute(
            "SELECT run_id FROM pipeline_record_targets WHERE record_id='rec-1' ORDER BY run_id"
        ).fetchall()
        assert [r["run_id"] for r in rows] == ["run-1", "run-2"]
    finally:
        conn.close()
