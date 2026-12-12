"""规则库与业务库分离：规则热更新不得与业务写入抢同一把写锁。

拆分前 rules 表和 companies/reports 等同在 bizatlas.sqlite。NL 编译、确认/停用
规则都写这个库，一旦有长写事务（批量入库、报告导出），规则写入就排队甚至
超时；WAL + busy_timeout 只是把「立刻报错」拖成「等 15 秒」。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from bizatlas.config import get_settings
from bizatlas.data.db import get_connection, init_db
from bizatlas.rules.engine import rule_fingerprint
from bizatlas.rules.nl_compiler import compile_rule_from_nl
from bizatlas.rules.store import (
    get_rules_connection,
    load_all_rules,
    rules_db_path,
    save_pilot_rule,
)


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("BIZATLAS_RULES_DIR", str(tmp_path / "rules"))
    monkeypatch.delenv("BIZATLAS_RULES_DB_PATH", raising=False)
    get_settings.cache_clear()
    init_db()
    yield tmp_path
    get_settings.cache_clear()


def test_rules_live_in_their_own_file(isolated):
    rule = compile_rule_from_nl("商誉占比超过 30% 就预警")
    save_pilot_rule(rule)
    assert rules_db_path().name == "rules.sqlite"
    assert rules_db_path().exists()

    # 业务库里不应再出现这条规则
    conn = get_connection()
    try:
        rows = conn.execute("SELECT count(*) FROM rules").fetchone()[0]
    finally:
        conn.close()
    assert rows == 0

    # 规则库里应在
    rc = get_rules_connection()
    try:
        ids = [r["id"] for r in rc.execute("SELECT id FROM rules")]
    finally:
        rc.close()
    assert rule["id"] in ids


def test_rule_write_does_not_block_on_business_write(isolated):
    """业务库被 BEGIN IMMEDIATE 占用时，规则写入仍应立即成功。"""
    busy = get_connection()
    try:
        busy.execute("BEGIN IMMEDIATE")
        busy.execute(
            "INSERT INTO companies (id, name, industry) VALUES ('co-lock', '占锁企业', '测试')"
        )
        # 同库写入应等锁（这里只验证「规则库不受影响」，所以不再往业务库写）
        save_pilot_rule(compile_rule_from_nl("流动比率低于 1.1 就预警"))
        busy.rollback()
    finally:
        busy.close()

    rules = load_all_rules()
    assert any(r.get("name") and "流动比率" in str(r.get("name")) for r in rules)


def test_legacy_rows_migrate_once(isolated):
    """历史部署把规则存在业务库 rules 表：首次连规则库时搬一次，且不重复搬。"""
    legacy = get_connection()
    try:
        legacy.executemany(
            "INSERT INTO rules (id, name, dimension, payload_json, version, status) "
            "VALUES (?,?,?,?,?,?)",
            [
                ("LEGACY1", "历史规则一", "财务", '{"id":"LEGACY1","condition":{"type":"threshold","metric":"商誉占比","op":">","value":0.5}}', "pilot", "active"),
                ("LEGACY2", "历史规则二", "财务", '{"id":"LEGACY2","condition":{"type":"threshold","metric":"流动比率","op":"<","value":0.7}}', "pilot", "pilot"),
            ],
        )
        legacy.commit()
    finally:
        legacy.close()

    # 规则库为空 → 触发迁移
    if rules_db_path().exists():
        rules_db_path().unlink()
    conn = get_rules_connection()
    try:
        assert conn.execute("SELECT count(*) FROM rules").fetchone()[0] == 2
    finally:
        conn.close()

    # 二次连接不重复搬（目标非空即跳过）
    conn = get_rules_connection()
    try:
        assert conn.execute("SELECT count(*) FROM rules").fetchone()[0] == 2
    finally:
        conn.close()


def test_legacy_table_absent_is_not_an_error(tmp_path, monkeypatch):
    """全新部署的业务库没有 rules 表，也不能因此读不到规则。"""
    monkeypatch.setenv("BIZATLAS_RULES_DIR", str(Path(__file__).parent.parent / "content" / "rules"))
    monkeypatch.setenv("BIZATLAS_DB_PATH", str(tmp_path / "fresh.sqlite"))
    monkeypatch.delenv("BIZATLAS_RULES_DB_PATH", raising=False)
    get_settings.cache_clear()
    try:
        rules = load_all_rules()
        assert rules and all("id" in r for r in rules)
    finally:
        get_settings.cache_clear()


def test_fingerprint_still_prevents_duplicates_across_dbs(isolated):
    a = compile_rule_from_nl("商誉占比超过 25% 就预警")
    b = compile_rule_from_nl("商誉占比超过 25% 就预警")
    save_pilot_rule(a)
    save_pilot_rule(b)
    conn = get_rules_connection()
    try:
        fp = rule_fingerprint(a)
        rows = [
            r["payload_json"] for r in conn.execute("SELECT payload_json FROM rules").fetchall()
        ]
    finally:
        conn.close()
    import json

    same = [r for r in rows if rule_fingerprint(json.loads(r)) == fp]
    assert len(same) == 1


def test_wal_enabled_on_rules_db(isolated):
    conn = get_rules_connection()
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        conn.close()


def test_business_db_still_has_legacy_table_for_compat(isolated):
    """老库表保留（只读），避免旧脚本/旧迁移脚本报 no such table。"""
    conn = get_connection()
    try:
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='rules'"
        ).fetchone() is not None
    finally:
        conn.close()
    _ = sqlite3  # 保持 import 显式，便于排查
