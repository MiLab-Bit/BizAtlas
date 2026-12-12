from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

import yaml

from bizatlas.config import get_settings
from bizatlas.data.db import get_connection
from bizatlas.rules.engine import load_rules as load_file_rules
from bizatlas.rules.engine import rule_fingerprint

logger = logging.getLogger("bizatlas.rules.store")

RULES_SCHEMA = """
CREATE TABLE IF NOT EXISTS rules (
  id TEXT PRIMARY KEY,
  name TEXT,
  dimension TEXT,
  payload_json TEXT,
  version TEXT,
  status TEXT
);
"""


def custom_rules_path() -> Path:
    return Path(get_settings().bizatlas_rules_dir) / "custom_pilot.yaml"


def rules_db_path() -> Path:
    """规则库路径：显式配置优先，否则落在业务库同目录的 rules.sqlite。"""
    settings = get_settings()
    if settings.bizatlas_rules_db_path:
        return Path(settings.bizatlas_rules_db_path)
    return Path(settings.bizatlas_db_path).parent / "rules.sqlite"


def _migrate_legacy_rows(conn: sqlite3.Connection) -> None:
    """把业务库里历史 rules 表的行搬一次（幂等：目标非空即跳过）。

    拆分前 rules 与业务表同库；迁移失败不能影响规则读取——文件规则始终可用。
    """
    try:
        if conn.execute("SELECT count(*) FROM rules").fetchone()[0]:
            return
        legacy = get_connection()
        try:
            try:
                rows = legacy.execute(
                    "SELECT id, name, dimension, payload_json, version, status FROM rules"
                ).fetchall()
            except sqlite3.OperationalError:
                return  # 老库里没有这张表：全新部署
        finally:
            legacy.close()
        for r in rows:
            conn.execute(
                "INSERT OR REPLACE INTO rules (id, name, dimension, payload_json, version, status) "
                "VALUES (?,?,?,?,?,?)",
                (r["id"], r["name"], r["dimension"], r["payload_json"], r["version"], r["status"]),
            )
        if rows:
            conn.commit()
            logger.info("规则库拆分：从业务库迁移 %d 条规则到 %s", len(rows), rules_db_path())
    except Exception as exc:  # noqa: BLE001
        logger.warning("规则库迁移跳过：%s: %s", type(exc).__name__, exc)


def get_rules_connection() -> sqlite3.Connection:
    """规则库连接（独立文件，不与业务写入抢锁）。"""
    path = rules_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.executescript(RULES_SCHEMA)
    _migrate_legacy_rows(conn)
    return conn


def load_all_rules() -> list[dict[str, Any]]:
    rules = load_file_rules()
    # DB custom rules（独立规则库）
    conn = get_rules_connection()
    try:
        rows = conn.execute(
            "SELECT id, name, dimension, payload_json, version, status FROM rules"
        ).fetchall()
    finally:
        conn.close()
    for r in rows:
        payload = json.loads(r["payload_json"] or "{}")
        payload.setdefault("id", r["id"])
        payload.setdefault("name", r["name"])
        payload.setdefault("dimension", r["dimension"])
        payload.setdefault("status", r["status"] or "pilot")
        payload.setdefault("version", r["version"] or "pilot")
        # avoid dup ids
        if not any(x.get("id") == payload.get("id") for x in rules):
            rules.append(payload)
    return rules


def save_pilot_rule(rule: dict[str, Any]) -> dict[str, Any]:
    rule = dict(rule)
    rule["status"] = rule.get("status") or "pilot"
    rule["contribute_to_score"] = bool(rule.get("contribute_to_score", False))

    # append yaml
    path = custom_rules_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: list[dict[str, Any]] = []
    if path.exists():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        existing = list(data.get("rules") or [])
    # 同 id（新规则已确定性生成）或同业务指纹（历史随机 id）都视为同一条，
    # 否则同一句「商誉占比 > 0.25」会被反复追加成多条。
    fp = rule_fingerprint(rule)
    existing = [
        r for r in existing if r.get("id") != rule.get("id") and rule_fingerprint(r) != fp
    ]
    existing.append(rule)
    path.write_text(
        yaml.safe_dump({"rules": existing}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    # upsert db（独立规则库）
    conn = get_rules_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO rules (id, name, dimension, payload_json, version, status) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                rule["id"],
                rule.get("name"),
                rule.get("dimension"),
                json.dumps(rule, ensure_ascii=False),
                rule.get("version", "pilot"),
                rule.get("status", "pilot"),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return rule


def activate_rule(rule_id: str) -> dict[str, Any]:
    rules = load_all_rules()
    target = next((r for r in rules if r.get("id") == rule_id), None)
    if not target:
        raise ValueError(f"rule not found: {rule_id}")
    target["status"] = "active"
    target["contribute_to_score"] = True
    return save_pilot_rule(target)
