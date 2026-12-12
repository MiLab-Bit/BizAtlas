"""hermes_core.quota — 每日 LLM 配额闸门（按 scope 原子计数，fail-closed）。

语义：每 scope 每日最多 limit 次（默认 3，LLM_QUOTA_LIMIT 可调；
0/off/none/unlimited/-1 = 不限）。配额在「即将真正调用供应商」的门控点
消费一次；缓存命中 / 编辑器稿 / 本地兜底不消费。DB 异常 fail-closed
（拒绝调用）——配额是成本闸门，不是装饰。

模块级 allow/used/limit_from_env 保留，便于存量调用点最小改动；
新代码优先用 QuotaGate 对象。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from typing import Any, Final

DEFAULT_LIMIT: Final = 3
_UNSET: Final = object()

_SCHEMA: Final = (
    "CREATE TABLE IF NOT EXISTS llm_quota ("
    "scope TEXT NOT NULL, day TEXT NOT NULL, "
    "n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(scope, day))"
)


def limit_from_env(default: int = DEFAULT_LIMIT) -> int | None:
    """解析 LLM_QUOTA_LIMIT；返回 None 表示不限。"""
    raw = os.getenv("LLM_QUOTA_LIMIT")
    if raw is None:
        return default
    raw = raw.strip().lower()
    if raw in ("", "0", "off", "none", "unlimited", "-1"):
        return None
    try:
        return max(1, int(raw))
    except ValueError:
        return default


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _connect(db_path: str) -> sqlite3.Connection:
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=5, isolation_level=None)
    con.execute("PRAGMA busy_timeout=5000")
    return con


def used(db_path: str, scope: str) -> int:
    """今日已消费次数（观测用，不消费配额）。"""
    con = _connect(db_path)
    try:
        con.execute(_SCHEMA)
        row = con.execute(
            "SELECT n FROM llm_quota WHERE scope=? AND day=?", (scope, _today())
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        con.close()


def allow(db_path: str, scope: str, limit: Any = _UNSET) -> bool:
    """尝试消费 1 次配额。放行 True；超限 False（调用方走本地兜底）。

    limit 缺省取 LLM_QUOTA_LIMIT（默认 3）；显式传 None = 不限。
    任何 DB 异常 → False（fail-closed）。
    """
    if limit is _UNSET:
        limit = limit_from_env()
    if limit is None:
        return True
    day = _today()
    con: sqlite3.Connection | None = None
    try:
        con = _connect(db_path)
        con.execute("BEGIN IMMEDIATE")
        con.execute(_SCHEMA)
        row = con.execute(
            "SELECT n FROM llm_quota WHERE scope=? AND day=?", (scope, day)
        ).fetchone()
        n = int(row[0]) if row else 0
        if n >= limit:
            con.execute("COMMIT")
            return False
        con.execute(
            "INSERT INTO llm_quota(scope, day, n) VALUES(?,?,1) "
            "ON CONFLICT(scope,day) DO UPDATE SET n=n+1",
            (scope, day),
        )
        con.execute("COMMIT")
        return True
    except Exception as exc:  # noqa: BLE001 — fail-closed 成本闸门
        print(f"[hermes.quota] DB error, denying call: {exc!r}", file=sys.stderr)
        try:
            if con is not None:
                con.execute("ROLLBACK")
        except Exception:  # noqa: BLE001
            pass
        return False
    finally:
        if con is not None:
            con.close()


class QuotaGate:
    """按产品持有独立 DB 路径的配额闸门对象。

    >>> gate = QuotaGate("/opt/cardio/data/llm_quota.db")
    >>> if not gate.allow(user_id):
    ...     return local_fallback()
    """

    def __init__(self, db_path: str | None = None, limit: int | Any = _UNSET):
        self.db_path = db_path
        self._limit = limit

    def _db(self) -> str:
        return self.db_path or os.getenv("OPENCLAW_QUOTA_DB", "/opt/shared/data/llm_quota.db")

    def allow(self, scope: str, limit: int | Any = _UNSET) -> bool:
        lim = self._limit if limit is _UNSET else limit
        return allow(self._db(), scope, lim)

    def used(self, scope: str) -> int:
        return used(self._db(), scope)

    def remaining(self, scope: str, limit: int | Any = _UNSET) -> int:
        lim = self._limit if limit is _UNSET else limit
        if lim is None:
            return -1
        return max(0, lim - self.used(scope))

    @staticmethod
    def limit_from_env(default: int = DEFAULT_LIMIT) -> int | None:
        return limit_from_env(default)
