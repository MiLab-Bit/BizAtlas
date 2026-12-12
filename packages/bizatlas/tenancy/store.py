"""组织（Org）与成员关系：多租户的归属实体。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from bizatlas.data.db import get_connection
from bizatlas.tenancy.context import ANONYMOUS_ORG_ID


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def personal_org_id(user_id: str) -> str:
    """一人一组织：注册即建，单人流程天然成立，不需要「先建团队再用」。"""
    return f"org-{user_id}"


def ensure_personal_org(user_id: str, name: str = "") -> str:
    """幂等创建个人组织并把用户挂为 owner。返回 org_id。"""
    org_id = personal_org_id(user_id)
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO orgs (id, name, created_at) VALUES (?, ?, ?)",
            (org_id, name or f"{user_id[:8]} 的组织", _now()),
        )
        conn.execute(
            "INSERT OR IGNORE INTO org_members (org_id, user_id, role, created_at) "
            "VALUES (?, ?, 'owner', ?)",
            (org_id, user_id, _now()),
        )
        conn.commit()
    finally:
        conn.close()
    return org_id


def primary_org_for(user_id: str | None) -> str:
    """返回用户的默认组织；未注册的调用方（演示/匿名）落在演示组织。"""
    if not user_id or user_id == "anonymous":
        return ANONYMOUS_ORG_ID
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT org_id FROM org_members WHERE user_id = ? ORDER BY created_at ASC LIMIT 1",
            (user_id,),
        ).fetchone()
    finally:
        conn.close()
    if row:
        return str(row["org_id"])
    # 账号存在但还没有组织（历史账号 / 迁移前注册）：补建个人组织
    return ensure_personal_org(user_id)


def list_members(org_id: str) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT org_id, user_id, role, created_at FROM org_members "
            "WHERE org_id = ? ORDER BY created_at ASC",
            (org_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def add_member(org_id: str, user_id: str, role: str = "member") -> str:
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO org_members (org_id, user_id, role, created_at) "
            "VALUES (?, ?, ?, ?)",
            (org_id, user_id, role, _now()),
        )
        conn.commit()
    finally:
        conn.close()
    return org_id


def create_org(name: str, owner_user_id: str) -> str:
    org_id = f"org-{uuid.uuid4().hex[:12]}"
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO orgs (id, name, created_at) VALUES (?, ?, ?)",
            (org_id, name or org_id, _now()),
        )
        conn.execute(
            "INSERT INTO org_members (org_id, user_id, role, created_at) VALUES (?, ?, 'owner', ?)",
            (org_id, owner_user_id, _now()),
        )
        conn.commit()
    finally:
        conn.close()
    return org_id
