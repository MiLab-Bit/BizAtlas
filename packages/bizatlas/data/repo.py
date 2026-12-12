from __future__ import annotations

import json
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

from bizatlas.config import get_settings
from bizatlas.contracts.models import Evidence, MetricValue
from bizatlas.data.db import get_connection
from bizatlas.tenancy.context import current_org_id


def _as_date(value: Any) -> date | None:
    """把库里的日期字符串收敛成 date；管道写入的 as_of 与契约类型保持一致。"""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _org(org_id: str | None) -> str:
    """租户归属：显式传入优先，否则取当前上下文；未设置直接报错，绝不回落全表。"""
    return org_id or current_org_id()


def create_company(
    name: str, industry: str = "", org_id: str | None = None, stock_code: str = ""
) -> dict[str, Any]:
    org = _org(org_id)
    company_id = f"co-{uuid.uuid4().hex[:10]}"
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO companies (id, name, industry, stock_code, org_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (company_id, name, industry, stock_code.strip() or None, org, _now()),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "id": company_id,
        "name": name,
        "industry": industry,
        "stock_code": stock_code.strip() or None,
        "org_id": org,
    }


def set_company_stock_code(
    company_id: str, stock_code: str, org_id: str | None = None
) -> bool:
    """绑定/更新股票代码（实时数据源取数用）。"""
    org = _org(org_id)
    conn = get_connection()
    try:
        cur = conn.execute(
            "UPDATE companies SET stock_code = ? WHERE id = ? AND org_id = ?",
            (stock_code.strip() or None, company_id, org),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def save_evidence(
    company_id: str, evidence: list[Evidence], org_id: str | None = None
) -> int:
    """持久化证据链：每条 MetricValue/RuleHit 关联的 Evidence 落到 evidence 表。

    阶段 1 之前，RiskResult.evidence_refs 只是孤儿 ID；现在解析阶段真正产出
    并存储 Evidence，证据链才闭合、可审计（见 contracts/integrity 防篡改）。
    """
    if not evidence:
        return 0
    org = _org(org_id)
    conn = get_connection()
    try:
        for ev in evidence:
            conn.execute(
                "INSERT INTO evidence "
                "(id, company_id, org_id, evidence_id, source_type, doc_id, page, bbox, doc_sha256, content_snippet, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"ev-{uuid.uuid4().hex[:12]}",
                    company_id,
                    org,
                    ev.evidence_id,
                    ev.source_type,
                    ev.doc_id,
                    ev.page,
                    ev.bbox,
                    ev.doc_sha256,
                    ev.content_snippet,
                    _now(),
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return len(evidence)


def list_evidence(company_id: str, org_id: str | None = None) -> list[Evidence]:
    org = _org(org_id)
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT evidence_id, source_type, doc_id, page, bbox, doc_sha256, content_snippet, created_at "
            "FROM evidence WHERE company_id = ? AND org_id = ? ORDER BY created_at ASC",
            (company_id, org),
        ).fetchall()
    finally:
        conn.close()
    return [Evidence(**dict(r)) for r in rows]


def get_company(company_id: str, org_id: str | None = None) -> dict[str, Any] | None:
    org = _org(org_id)
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id, name, industry, stock_code, created_at "
            "FROM companies WHERE id = ? AND org_id = ?",
            (company_id, org),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_companies(limit: int = 50, org_id: str | None = None) -> list[dict[str, Any]]:
    org = _org(org_id)
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, name, industry, stock_code, created_at FROM companies WHERE org_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (org, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_document(document_id: str, org_id: str | None = None) -> dict[str, Any] | None:
    org = _org(org_id)
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id, company_id, filename, path, status, created_at FROM documents "
            "WHERE id = ? AND org_id = ?",
            (document_id, org),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_company_by_name(name: str, org_id: str | None = None) -> dict[str, Any] | None:
    """按名称取企业（案例样本等固定企业用，避免重复建）。"""
    org = _org(org_id)
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id, name, industry, created_at FROM companies "
            "WHERE name = ? AND org_id = ? ORDER BY created_at ASC LIMIT 1",
            (name, org),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def save_document(
    company_id: str,
    filename: str,
    dest: Path,
    status: str = "parsed",
    org_id: str | None = None,
) -> str:
    org = _org(org_id)
    doc_id = f"doc-{uuid.uuid4().hex[:10]}"
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO documents (id, company_id, org_id, filename, path, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (doc_id, company_id, org, filename, str(dest), status, _now()),
        )
        conn.commit()
    finally:
        conn.close()
    return doc_id


def replace_metrics(
    company_id: str, metrics: list[MetricValue], org_id: str | None = None
) -> int:
    org = _org(org_id)
    conn = get_connection()
    try:
        conn.execute(
            "DELETE FROM financial_metrics WHERE company_id = ? AND org_id = ?",
            (company_id, org),
        )
        for m in metrics:
            mid = f"m-{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO financial_metrics "
                "(id, company_id, org_id, name, value, unit, tier, as_of, source_json, "
                "evidence_refs, confidence) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    mid,
                    company_id,
                    org,
                    m.name,
                    m.value,
                    m.unit,
                    m.tier.value,
                    m.as_of.isoformat() if m.as_of else None,
                    m.source.model_dump_json() if m.source else "{}",
                    json.dumps(m.evidence_refs or [], ensure_ascii=False),
                    m.confidence,
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return len(metrics)


def load_metrics(company_id: str, org_id: str | None = None) -> list[MetricValue]:
    from bizatlas.contracts.models import DataTier, MetricSource

    org = _org(org_id)
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT name, value, unit, tier, as_of, source_json, evidence_refs, confidence "
            "FROM financial_metrics WHERE company_id = ? AND org_id = ?",
            (company_id, org),
        ).fetchall()
    finally:
        conn.close()

    out: list[MetricValue] = []
    for r in rows:
        src_raw = json.loads(r["source_json"] or "{}")
        source = MetricSource(**src_raw) if src_raw else None
        ev_refs = json.loads(r["evidence_refs"] or "[]") if r["evidence_refs"] else []
        out.append(
            MetricValue(
                name=r["name"],
                value=r["value"],
                unit=r["unit"] or "",
                tier=DataTier(r["tier"] or "L1"),
                as_of=_as_date(r["as_of"]),
                source=source,
                evidence_refs=ev_refs,
                # 迁移前的存量行没有可信度记录：给 0.6（未知中等），不冒充 0.95
                confidence=0.6 if r["confidence"] is None else float(r["confidence"]),
            )
        )
    return out


def save_risk_score(
    company_id: str, risk_payload: dict[str, Any], org_id: str | None = None
) -> str:
    """持久化一次风控评分，返回评分行 id。

    去重：若该企业最新一条评分的关键字段（grade / score / master_scale / pd / reason_codes）
    与本次完全一致，则复用既有行、不新增记录。

    原因：只读型接口（GET /v1/risk/{company_id} 等）每次调用都会跑一次完整研判，
    不去重会让 risk_scores 随访问量线性膨胀——历史数据里单个企业一度堆积 4000+ 行，
    直接把 SQLite 撑到 100MB 量级。分数真正发生变化时仍会正常写入新行，历史轨迹不丢。
    """
    grade = risk_payload.get("grade")
    score = risk_payload.get("score")
    master_scale = risk_payload.get("master_scale")
    pd_value = risk_payload.get("pd")
    reason_codes_json = (
        json.dumps(risk_payload.get("modules", {}).get("reason_codes"), ensure_ascii=False)
        if risk_payload.get("modules") else None
    )
    payload_json = json.dumps(risk_payload, ensure_ascii=False)
    org = _org(org_id)

    conn = get_connection()
    try:
        latest = conn.execute(
            "SELECT id, grade, score, master_scale, pd, reason_codes_json FROM risk_scores "
            "WHERE company_id = ? AND org_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
            (company_id, org),
        ).fetchone()
        # 同分复用：关键字段全等则视为重复计算，直接返回既有 id
        if latest is not None and (
            latest["grade"] == grade
            and latest["score"] == score
            and latest["master_scale"] == master_scale
            and latest["pd"] == pd_value
            and latest["reason_codes_json"] == reason_codes_json
        ):
            return str(latest["id"])

        rid = f"rs-{uuid.uuid4().hex[:10]}"
        conn.execute(
            "INSERT INTO risk_scores (id, company_id, org_id, grade, score, master_scale, pd, reason_codes_json, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                rid,
                company_id,
                org,
                grade,
                score,
                master_scale,
                pd_value,
                reason_codes_json,
                payload_json,
                _now(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return rid


def save_report(
    company_id: str,
    template_id: str,
    payload: dict[str, Any],
    status: str = "generated",
    org_id: str | None = None,
) -> str:
    org = _org(org_id)
    report_id = f"rp-{uuid.uuid4().hex[:10]}"
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO reports (id, company_id, org_id, template_id, status, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                report_id,
                company_id,
                org,
                template_id,
                status,
                json.dumps(payload, ensure_ascii=False),
                _now(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return report_id


def list_reports(limit: int = 40, org_id: str | None = None) -> list[dict[str, Any]]:
    from bizatlas.report.titles import make_analysis_title, status_label

    org = _org(org_id)
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, company_id, template_id, status, payload_json, created_at FROM reports "
            "WHERE org_id = ? ORDER BY created_at DESC LIMIT ?",
            (org, limit),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            payload = json.loads(item.pop("payload_json") or "{}")
            company = payload.get("company") or {}
            title = payload.get("analysis_title") or make_analysis_title(
                company,
                {"grade": payload.get("grade")},
                str(item.get("template_id") or "risk_onepager"),
            )
            kind = (
                "信用背调"
                if item.get("template_id") == "credit_assessment"
                else "风险摘要"
            )
            out.append(
                {
                    "id": item["id"],
                    "company_id": item["company_id"],
                    "company_name": company.get("name") or item["company_id"],
                    "template_id": item.get("template_id"),
                    "kind": kind,
                    "title": title,
                    "grade": payload.get("grade"),
                    "headline": payload.get("headline"),
                    "status": item.get("status"),
                    "status_label": status_label(item.get("status")),
                    "created_at": item.get("created_at"),
                }
            )
        return out
    finally:
        conn.close()


def get_report(report_id: str, org_id: str | None = None) -> dict[str, Any] | None:
    org = _org(org_id)
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id, company_id, template_id, status, payload_json, created_at "
            "FROM reports WHERE id = ? AND org_id = ?",
            (report_id, org),
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["payload"] = json.loads(data.pop("payload_json") or "{}")
        return data
    finally:
        conn.close()


def upload_dir_for(company_id: str) -> Path:
    settings = get_settings()
    path = Path(settings.bizatlas_upload_dir) / company_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def export_dir() -> Path:
    settings = get_settings()
    path = Path(settings.bizatlas_export_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


def ensure_company(
    company_id: str,
    name: str,
    industry: str = "",
    org_id: str | None = None,
    stock_code: str = "",
) -> dict[str, Any]:
    org = _org(org_id)
    existing = get_company(company_id, org_id=org)
    if existing:
        return existing
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO companies (id, name, industry, stock_code, org_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (company_id, name, industry, stock_code.strip() or None, org, _now()),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "id": company_id,
        "name": name,
        "industry": industry,
        "stock_code": stock_code.strip() or None,
    }


def save_workflow(
    template_id: str,
    company_id: str,
    stage: str,
    payload: dict[str, Any],
    workflow_id: str | None = None,
    org_id: str | None = None,
) -> str:
    org = _org(org_id)
    wid = workflow_id or f"wf-{uuid.uuid4().hex[:10]}"
    conn = get_connection()
    try:
        if workflow_id:
            conn.execute(
                "UPDATE workflows SET stage = ?, payload_json = ?, updated_at = ? "
                "WHERE id = ? AND org_id = ?",
                (stage, json.dumps(payload, ensure_ascii=False), _now(), wid, org),
            )
        else:
            conn.execute(
                "INSERT INTO workflows "
                "(id, template_id, company_id, org_id, stage, payload_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    wid,
                    template_id,
                    company_id,
                    org,
                    stage,
                    json.dumps(payload, ensure_ascii=False),
                    _now(),
                    _now(),
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return wid


def get_workflow(workflow_id: str, org_id: str | None = None) -> dict[str, Any] | None:
    org = _org(org_id)
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id, template_id, company_id, stage, payload_json, created_at, updated_at "
            "FROM workflows WHERE id = ? AND org_id = ?",
            (workflow_id, org),
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["payload"] = json.loads(data.pop("payload_json") or "{}")
        return data
    finally:
        conn.close()


def list_workflows(limit: int = 30, org_id: str | None = None) -> list[dict[str, Any]]:
    org = _org(org_id)
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, template_id, company_id, stage, created_at, updated_at "
            "FROM workflows WHERE org_id = ? ORDER BY updated_at DESC LIMIT ?",
            (org, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()



def save_event(
    company_id: str,
    event: str,
    value: bool | int = 1,
    source: str = "",
    as_of: str | None = None,
    org_id: str | None = None,
) -> str:
    """登记企业级事件（同一 company+event 覆盖写，保留最新来源）。"""
    org = _org(org_id)
    eid = f"ev-{uuid.uuid4().hex[:12]}"
    conn = get_connection()
    try:
        conn.execute(
            "DELETE FROM company_events WHERE company_id = ? AND event = ? AND org_id = ?",
            (company_id, event, org),
        )
        conn.execute(
            "INSERT INTO company_events (id, company_id, event, value, source, as_of, org_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (eid, company_id, event, 1 if value else 0, source, as_of, org),
        )
        conn.commit()
    finally:
        conn.close()
    return eid


def load_events(company_id: str, org_id: str | None = None) -> dict[str, bool]:
    """读取企业事件为 {event: bool}，供规则引擎与 veto 判定。"""
    org = _org(org_id)
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT event, value FROM company_events WHERE company_id = ? AND org_id = ?",
            (company_id, org),
        ).fetchall()
    finally:
        conn.close()
    return {str(r["event"]): bool(r["value"]) for r in rows}
