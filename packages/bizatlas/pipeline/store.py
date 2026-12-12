from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

from bizatlas.data.db import get_connection, init_db
from bizatlas.pipeline.errors import PipelineConflict
from bizatlas.pipeline.models import (
    BatchOutcome,
    NormalizedRecord,
    QualityIssue,
    canonical_json,
    content_fingerprint,
    stable_id,
)
from bizatlas.pipeline.normalization import _normal_name

STATS = (
    "read_count", "success_count", "failed_count", "duplicate_count", "quarantined_count",
    "inserted_count", "updated_count", "stale_count", "warning_count",
)
TARGET_TABLES = {"companies", "financial_metrics", "entities_relations"}


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _elapsed_ms(started_at: str) -> float:
    try:
        start = datetime.fromisoformat(started_at)
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        return round(max(0.0, (datetime.now(UTC) - start).total_seconds() * 1000), 3)
    except ValueError:
        return 0.0


def _clean_error(exc: BaseException) -> str:
    return " ".join(str(exc).split())[:1000] or type(exc).__name__


def _decode(row: sqlite3.Row | dict[str, Any] | None, *json_fields: str) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for field in json_fields:
        default = "[]" if field in {"errors_json", "warnings_json", "error_history_json"} else "{}"
        try:
            data[field.removesuffix("_json")] = json.loads(data.get(field) or default)
        except (TypeError, json.JSONDecodeError):
            data[field.removesuffix("_json")] = None
        data.pop(field, None)
    return data


class RecordRejected(ValueError):
    def __init__(self, issues: list[QualityIssue]) -> None:
        super().__init__(issues[0].message if issues else "记录被拒绝")
        self.issues = issues


class PipelineStore:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = str(db_path) if db_path else None

    def initialize(self) -> None:
        init_db(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        return get_connection(self.db_path)

    def get_run(self, run_id: str, org_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM pipeline_runs WHERE id=? AND org_id=?", (run_id, org_id)
            ).fetchone()
            return _decode(row, "request_json")
        finally:
            conn.close()

    def get_checkpoint(self, org_id: str, source_id: str, record_type: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM pipeline_checkpoints WHERE org_id=? AND source_id=? AND record_type=?",
                (org_id, source_id, record_type),
            ).fetchone()
            return _decode(row, "state_json")
        finally:
            conn.close()

    def start_run(
        self,
        *,
        org_id: str,
        source_id: str,
        record_type: str,
        mode: str,
        request: dict[str, Any],
        idempotency_key: str | None = None,
        initial_watermark: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        semantic_request = {
            "source_id": source_id, "record_type": record_type, "mode": mode,
            "since": request.get("since") if mode == "range" else None,
            "until": request.get("until") if mode == "range" else None,
        }
        request_hash = content_fingerprint(semantic_request)
        run_id = (
            stable_id("run", org_id, source_id, record_type, idempotency_key, length=32)
            if idempotency_key else f"run-{uuid.uuid4().hex}"
        )
        conn = self._connect()
        try:
            if idempotency_key:
                existing = conn.execute(
                    "SELECT * FROM pipeline_runs WHERE org_id=? AND source_id=? AND record_type=? AND idempotency_key=?",
                    (org_id, source_id, record_type, idempotency_key),
                ).fetchone()
                if existing:
                    if existing["request_hash"] != request_hash:
                        raise PipelineConflict("同一 idempotency_key 不能用于不同同步范围", run_id=existing["id"])
                    return _decode(existing, "request_json"), True
            now = utc_now()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """INSERT INTO pipeline_runs
                    (id,org_id,source_id,record_type,mode,status,idempotency_key,request_hash,request_json,watermark,started_at)
                    VALUES (?,?,?,?,?,'running',?,?,?,?,?)""",
                    (run_id, org_id, source_id, record_type, mode, idempotency_key, request_hash, canonical_json(request), initial_watermark, now),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                if idempotency_key:
                    existing = conn.execute(
                        "SELECT * FROM pipeline_runs WHERE org_id=? AND source_id=? AND record_type=? AND idempotency_key=?",
                        (org_id, source_id, record_type, idempotency_key),
                    ).fetchone()
                    if existing:
                        if existing["request_hash"] != request_hash:
                            raise PipelineConflict("同一 idempotency_key 不能用于不同同步范围", run_id=existing["id"]) from exc
                        return _decode(existing, "request_json"), True
                active = conn.execute(
                    "SELECT id FROM pipeline_runs WHERE org_id=? AND source_id=? AND record_type=? AND status='running'",
                    (org_id, source_id, record_type),
                ).fetchone()
                if active:
                    raise PipelineConflict("该数据流已有运行中的任务", run_id=active["id"]) from exc
                raise
            return self.get_run(run_id, org_id), False  # type: ignore[return-value]
        finally:
            conn.close()

    def resume_run(self, run_id: str, org_id: str) -> dict[str, Any]:
        run = self.get_run(run_id, org_id)
        if not run:
            raise ValueError("同步任务不存在或不属于当前组织")
        if run["status"] == "succeeded" and run["stream_done"]:
            return run
        conn = self._connect()
        try:
            conn.execute(
                """UPDATE pipeline_batches SET status='interrupted', error_code='RUN_INTERRUPTED',
                   error_message=COALESCE(error_message,'进程中断，已由恢复任务接替'), finished_at=COALESCE(finished_at,?)
                   WHERE run_id=? AND status='running'""",
                (utc_now(), run_id),
            )
            conn.execute(
                """UPDATE pipeline_runs SET status='running', error_code=NULL, error_message=NULL,
                   finished_at=NULL, duration_ms=0 WHERE id=? AND org_id=?""",
                (run_id, org_id),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_run(run_id, org_id) or run

    def start_batch(self, run: dict[str, Any], cursor: str | None) -> dict[str, Any]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            sequence = conn.execute(
                "SELECT COALESCE(MAX(sequence),0)+1 AS n FROM pipeline_batches WHERE run_id=?", (run["id"],)
            ).fetchone()["n"]
            batch_id = stable_id("batch", run["id"], str(sequence), length=28)
            now = utc_now()
            conn.execute(
                """INSERT INTO pipeline_batches
                (id,run_id,org_id,source_id,sequence,cursor_before,status,started_at)
                VALUES (?,?,?,?,?,?,'running',?)""",
                (batch_id, run["id"], run["org_id"], run["source_id"], sequence, cursor, now),
            )
            conn.execute("UPDATE pipeline_runs SET batch_count=batch_count+1 WHERE id=?", (run["id"],))
            conn.commit()
            row = conn.execute("SELECT * FROM pipeline_batches WHERE id=?", (batch_id,)).fetchone()
            return _decode(row, "error_history_json")  # type: ignore[return-value]
        finally:
            conn.close()

    def record_attempt(
        self, batch_id: str, history: list[dict[str, Any]], *, success: bool = False
    ) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE pipeline_batches SET attempts=?, error_history_json=? WHERE id=?",
                (len(history), canonical_json(history), batch_id),
            )
            conn.commit()
        finally:
            conn.close()

    def fail_batch(
        self, batch: dict[str, Any], exc: BaseException, history: list[dict[str, Any]]
    ) -> None:
        code = getattr(exc, "code", type(exc).__name__.upper())
        message = _clean_error(exc)
        now = utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing_batch = conn.execute(
                "SELECT attempts,error_history_json FROM pipeline_batches WHERE id=?", (batch["id"],)
            ).fetchone()
            if not history and existing_batch and existing_batch["attempts"]:
                history = json.loads(existing_batch["error_history_json"] or "[]")
            conn.execute(
                """UPDATE pipeline_batches SET status='failed', attempts=?, error_code=?, error_message=?,
                   error_history_json=?, finished_at=?, duration_ms=? WHERE id=?""",
                (len(history), code, message, canonical_json(history), now, _elapsed_ms(batch["started_at"]), batch["id"]),
            )
            run = conn.execute("SELECT * FROM pipeline_runs WHERE id=?", (batch["run_id"],)).fetchone()
            status = "failed_partial" if run["batch_count"] > 1 or run["success_count"] else "failed"
            conn.execute(
                """UPDATE pipeline_runs SET status=?, error_code=?, error_message=?, finished_at=?, duration_ms=?
                   WHERE id=?""",
                (status, code, message, now, _elapsed_ms(run["started_at"]), run["id"]),
            )
            conn.commit()
        finally:
            conn.close()

    def finish_run(self, run_id: str, org_id: str) -> dict[str, Any]:
        conn = self._connect()
        try:
            run = conn.execute("SELECT * FROM pipeline_runs WHERE id=? AND org_id=?", (run_id, org_id)).fetchone()
            if not run:
                raise ValueError("同步任务不存在")
            status = "failed_partial" if run["error_code"] or run["failed_count"] or run["quarantined_count"] else "succeeded"
            now = utc_now()
            conn.execute(
                """UPDATE pipeline_runs SET status=?, stream_done=1, next_cursor=NULL,
                   finished_at=?, duration_ms=? WHERE id=?""",
                (status, now, _elapsed_ms(run["started_at"]), run_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM pipeline_runs WHERE id=?", (run_id,)).fetchone()
            return _decode(row, "request_json")  # type: ignore[return-value]
        finally:
            conn.close()

    def _quarantine(
        self,
        conn: sqlite3.Connection,
        record: NormalizedRecord,
        run: dict[str, Any],
        batch: dict[str, Any],
        now: str,
        stats: dict[str, int],
        errors: list[dict[str, Any]],
    ) -> None:
        raw_fp = content_fingerprint(record.raw)
        qid = stable_id("quarantine", run["org_id"], record.source_id, record.record_type, record.external_key, raw_fp, length=32)
        existing = conn.execute("SELECT status FROM pipeline_quarantine WHERE id=?", (qid,)).fetchone()
        if existing and existing["status"] == "quarantined":
            stats["duplicate_count"] += 1
        error_data = [issue.model_dump() for issue in record.issues]
        normalized = {"payload": record.payload, "company_key": record.company_key, "warnings": [w.model_dump() for w in record.warnings]}
        conn.execute(
            """INSERT INTO pipeline_quarantine
            (id,org_id,source_id,record_type,external_key,company_key,raw_fingerprint,raw_json,normalized_json,
             errors_json,status,attempts,first_run_id,last_run_id,first_batch_id,last_batch_id,first_seen_at,last_seen_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,'quarantined',1,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
             status='quarantined', errors_json=excluded.errors_json, normalized_json=excluded.normalized_json,
             attempts=pipeline_quarantine.attempts+1, last_run_id=excluded.last_run_id,
             last_batch_id=excluded.last_batch_id, last_seen_at=excluded.last_seen_at,
             resolved_at=NULL, resolved_run_id=NULL, resolution_note=NULL""",
            (qid, run["org_id"], record.source_id, record.record_type, record.external_key, record.company_key,
             raw_fp, canonical_json(record.raw), canonical_json(normalized), canonical_json(error_data),
             run["id"], run["id"], batch["id"], batch["id"], now, now),
        )
        stats["failed_count"] += 1
        stats["quarantined_count"] += 1
        stats["warning_count"] += len(record.warnings)
        errors.append({"external_key": record.external_key, "quarantine_id": qid, "issues": error_data})

    def _save_record(
        self,
        conn: sqlite3.Connection,
        record: NormalizedRecord,
        run: dict[str, Any],
        batch: dict[str, Any],
        now: str,
    ) -> tuple[str, str | None, list[tuple[str, str]]]:
        existing = conn.execute(
            """SELECT * FROM pipeline_records WHERE org_id=? AND source_id=? AND record_type=? AND external_key=?""",
            (run["org_id"], record.source_id, record.record_type, record.external_key),
        ).fetchone()
        record_id = existing["id"] if existing else stable_id("record", run["org_id"], record.source_id, record.record_type, record.external_key)
        if existing:
            version = conn.execute(
                "SELECT id FROM pipeline_record_versions WHERE record_id=? AND fingerprint=?",
                (record_id, record.fingerprint),
            ).fetchone()
            if version or existing["fingerprint"] == record.fingerprint:
                return "duplicate", existing["company_id"], []
        is_stale = bool(
            existing and existing["observed_at"] and record.observed_at
            and record.observed_at < existing["observed_at"]
        )
        if not existing:
            conn.execute(
                """INSERT INTO pipeline_records
                (id,org_id,source_id,record_type,external_key,company_key,observed_at,fingerprint,payload_json,raw_json,
                 warnings_json,first_seen_at,last_seen_at,last_run_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (record_id, run["org_id"], record.source_id, record.record_type, record.external_key,
                 record.company_key, record.observed_at, record.fingerprint, canonical_json(record.payload),
                 canonical_json(record.raw), canonical_json([w.model_dump() for w in record.warnings]), now, now, run["id"]),
            )
        company_id: str | None = existing["company_id"] if existing else None
        targets: list[tuple[str, str]] = []
        if not is_stale:
            company_id, targets = self._materialize(
                conn, run["org_id"], record, record_id, run_id=run["id"]
            )
            conn.execute(
                """UPDATE pipeline_records SET company_key=?, company_id=?, observed_at=?, fingerprint=?,
                   payload_json=?, raw_json=?, warnings_json=?, status='active', last_seen_at=?, last_run_id=?
                   WHERE id=?""",
                (record.company_key, company_id, record.observed_at, record.fingerprint, canonical_json(record.payload),
                 canonical_json(record.raw), canonical_json([w.model_dump() for w in record.warnings]), now, run["id"], record_id),
            )
        version_id = stable_id("version", record_id, record.fingerprint, length=32)
        conn.execute(
            """INSERT INTO pipeline_record_versions
            (id,record_id,org_id,run_id,batch_id,fingerprint,observed_at,payload_json,raw_json,is_stale,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (version_id, record_id, run["org_id"], run["id"], batch["id"], record.fingerprint,
             record.observed_at, canonical_json(record.payload), canonical_json(record.raw), int(is_stale), now),
        )
        for target_table, target_key in targets:
            conn.execute(
                """INSERT INTO pipeline_record_targets
                (record_id,org_id,target_table,target_key,run_id,batch_id,created_at) VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(record_id,target_table,target_key,run_id) DO NOTHING""",
                (record_id, run["org_id"], target_table, target_key, run["id"], batch["id"], now),
            )
        conn.execute(
            """UPDATE pipeline_quarantine SET status='resolved', resolved_at=?, resolved_run_id=?,
               resolution_note='同一外部键的有效记录已入库'
               WHERE org_id=? AND source_id=? AND record_type=? AND external_key=? AND status='quarantined'""",
            (now, run["id"], run["org_id"], record.source_id, record.record_type, record.external_key),
        )
        return "stale" if is_stale else ("updated" if existing else "inserted"), company_id, targets

    @staticmethod
    def _record_metric_history(
        conn: sqlite3.Connection,
        org_id: str,
        metric_id: str,
        company_id: str,
        name: str,
        *,
        value: Any,
        unit: Any,
        period: Any,
        run_id: str | None,
        record_id: str,
    ) -> None:
        """值或报告期没变就不追加，重复全量同步不该把历史灌成噪声。"""
        if not run_id:
            return
        previous = conn.execute(
            """SELECT value,as_of FROM pipeline_metric_history WHERE org_id=? AND metric_id=?
               ORDER BY created_at DESC, rowid DESC LIMIT 1""",
            (org_id, metric_id),
        ).fetchone()
        same_period = (previous["as_of"] or None) == (period or None) if previous else False
        if previous and same_period:
            try:
                if float(previous["value"] or 0) == float(value or 0):
                    return
            except (TypeError, ValueError):
                if str(previous["value"]) == str(value):
                    return
        history_id = stable_id(
            "mh", org_id, metric_id, str(value), str(period), run_id, length=32
        )
        conn.execute(
            """INSERT OR IGNORE INTO pipeline_metric_history
               (id,org_id,metric_id,company_id,name,value,unit,as_of,run_id,record_id,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                history_id,
                org_id,
                metric_id,
                company_id,
                name,
                value,
                unit,
                period,
                run_id,
                record_id,
                utc_now(),
            ),
        )

    def metric_history(
        self, org_id: str, company_id: str, name: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """SELECT metric_id,value,unit,as_of,run_id,record_id,created_at
                   FROM pipeline_metric_history WHERE org_id=? AND company_id=? AND name=?
                   ORDER BY created_at DESC, rowid DESC LIMIT ?""",
                (org_id, company_id, name, limit),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def _identity_keys(company: dict[str, Any], source_id: str, record_type: str) -> list[str]:
        keys: list[str] = []
        if company.get("credit_code"):
            keys.append(f"credit:{company['credit_code']}")
        if company.get("stock_code"):
            keys.append(f"stock:{company['stock_code']}")
        if company.get("external_id") and (record_type == "company" or len(keys) == 0 and not company.get("name")):
            keys.append(f"source:{source_id}:{company['external_id']}")
        if not keys and company.get("name"):
            keys.append(f"name:{_normal_name(str(company['name']))}")
        return keys

    def _ensure_company(
        self, conn: sqlite3.Connection, org_id: str, record: NormalizedRecord
    ) -> str:
        company = record.payload if record.record_type == "company" else record.payload.get("company") or record.payload.get("source") or {}
        keys = self._identity_keys(company, record.source_id, record.record_type)
        found: set[str] = set()
        for key in keys:
            row = conn.execute(
                "SELECT company_id FROM pipeline_entities WHERE org_id=? AND entity_key=?", (org_id, key)
            ).fetchone()
            if row:
                found.add(row["company_id"])
        name = str(company.get("name") or "").strip()
        stock = str(company.get("stock_code") or "").strip() or None
        if not found and (name or stock):
            clauses, params = [], [org_id]
            if name:
                clauses.append("name=?")
                params.append(name)
            if stock:
                clauses.append("stock_code=?")
                params.append(stock)
            rows = conn.execute(
                f"SELECT id,name,stock_code FROM companies WHERE org_id=? AND ({' OR '.join(clauses)})",
                params,
            ).fetchall()
            exact = [r for r in rows if (name and r["name"] == name) or (stock and r["stock_code"] == stock)]
            if len({r["id"] for r in exact}) == 1:
                row = exact[0]
                if stock and row["stock_code"] and row["stock_code"] != stock:
                    raise RecordRejected([QualityIssue(code="COMPANY_ID_CONFLICT", field="stock_code", message="企业名称与股票代码指向冲突记录")])
                found.add(row["id"])
            elif len({r["id"] for r in exact}) > 1:
                raise RecordRejected([QualityIssue(code="AMBIGUOUS_COMPANY", field="company", message="企业标识匹配到多家公司，需人工确认")])
        if len(found) > 1:
            raise RecordRejected([QualityIssue(code="AMBIGUOUS_COMPANY", field="company", message="企业别名指向多家公司，需人工合并")])
        if found:
            company_id = next(iter(found))
        else:
            if not name:
                raise RecordRejected([QualityIssue(code="UNRESOLVED_COMPANY", field="company", message="无法定位已有企业且记录未提供企业名称")])
            company_id = stable_id("co", org_id, record.company_key or f"name:{_normal_name(name)}", length=16)
            conn.execute(
                "INSERT INTO companies (id,name,industry,stock_code,org_id,created_at) VALUES (?,?,?,?,?,?)",
                (company_id, name, company.get("industry"), stock, org_id, utc_now()),
            )
        if record.record_type == "company":
            conn.execute(
                """UPDATE companies SET name=COALESCE(?,name),
                   industry=CASE WHEN ? IS NOT NULL AND ?!='' THEN ? ELSE industry END,
                   stock_code=COALESCE(?,stock_code) WHERE id=? AND org_id=?""",
                (name or None, company.get("industry"), company.get("industry"), company.get("industry"), stock, company_id, org_id),
            )
        display_name = name or company_id
        for key in keys:
            previous = conn.execute(
                "SELECT company_id FROM pipeline_entities WHERE org_id=? AND entity_key=?", (org_id, key)
            ).fetchone()
            if previous and previous["company_id"] != company_id:
                raise RecordRejected([QualityIssue(code="COMPANY_ID_CONFLICT", field=key, message="企业别名已绑定其他公司")])
            conn.execute(
                """INSERT INTO pipeline_entities
                (org_id,entity_key,company_id,display_name,credit_code,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(org_id,entity_key) DO UPDATE SET
                display_name=excluded.display_name, credit_code=COALESCE(excluded.credit_code,pipeline_entities.credit_code), updated_at=excluded.updated_at""",
                (org_id, key, company_id, display_name, company.get("credit_code"), utc_now(), utc_now()),
            )
        return company_id

    def _materialize(
        self,
        conn: sqlite3.Connection,
        org_id: str,
        record: NormalizedRecord,
        record_id: str,
        *,
        run_id: str | None = None,
    ) -> tuple[str, list[tuple[str, str]]]:
        company_id = self._ensure_company(conn, org_id, record)
        if record.record_type == "company":
            return company_id, [("companies", company_id)]
        if record.record_type in {"financial", "operation"}:
            targets: list[tuple[str, str]] = []
            for metric in record.payload["metrics"]:
                name = metric["name"]
                latest = conn.execute(
                    """SELECT id,as_of FROM financial_metrics WHERE org_id=? AND company_id=? AND name=?
                       ORDER BY as_of DESC, rowid DESC LIMIT 1""",
                    (org_id, company_id, name),
                ).fetchone()
                period = record.payload.get("period")
                if latest and latest["as_of"] and period and str(latest["as_of"]) > period:
                    continue
                metric_id = latest["id"] if latest else stable_id("m", org_id, company_id, name, length=24)
                source = {"type": "api", "ref": f"pipeline:{record.source_id}:{record.external_key}", "page": None}
                values = (company_id, org_id, name, metric["value"], metric["unit"], "L1", period,
                          canonical_json(source), "[]", 0.9)
                if latest:
                    conn.execute(
                        """UPDATE financial_metrics SET value=?,unit=?,tier=?,as_of=?,source_json=?,evidence_refs=?,confidence=?
                           WHERE id=? AND org_id=?""",
                        (metric["value"], metric["unit"], "L1", period, canonical_json(source), "[]", 0.9, metric_id, org_id),
                    )
                else:
                    conn.execute(
                        """INSERT INTO financial_metrics
                        (id,company_id,org_id,name,value,unit,tier,as_of,source_json,evidence_refs,confidence)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (metric_id, *values),
                    )
                self._record_metric_history(
                    conn,
                    org_id,
                    metric_id,
                    company_id,
                    name,
                    value=metric["value"],
                    unit=metric["unit"],
                    period=period,
                    run_id=run_id,
                    record_id=record_id,
                )
                targets.append(("financial_metrics", metric_id))
            return company_id, targets
        if record.record_type == "relation":
            relation_id = stable_id("rel", org_id, record.source_id, record.external_key, length=24)
            source = record.payload["source"]
            target = record.payload["target"]
            conn.execute(
                """INSERT INTO entities_relations (id,company_id,org_id,src,rel,dst,props_json)
                   VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                   company_id=excluded.company_id, src=excluded.src, rel=excluded.rel, dst=excluded.dst, props_json=excluded.props_json""",
                (relation_id, company_id, org_id, source.get("name") or company_id,
                 record.payload["relation_type"], target.get("name") or target.get("credit_id") or target.get("credit_code"),
                 canonical_json(record.payload)),
            )
            return company_id, [("entities_relations", relation_id)]
        raise RecordRejected([QualityIssue(code="UNKNOWN_RECORD_TYPE", message=f"未知类型 {record.record_type}")])

    def commit_batch(
        self,
        *,
        run: dict[str, Any],
        batch: dict[str, Any],
        records: list[NormalizedRecord],
        next_cursor: str | None,
        watermark: str | None,
        attempts: int,
        history: list[dict[str, Any]],
    ) -> BatchOutcome:
        stats = {key: 0 for key in STATS}
        stats["read_count"] = len(records)
        errors: list[dict[str, Any]] = []
        # 同页同键但内容冲突时不确定性覆盖：整组隔离。
        grouped: dict[str, set[str]] = {}
        for rec in records:
            if rec.ok:
                grouped.setdefault(rec.external_key, set()).add(rec.fingerprint)
        conflicts = {key for key, fps in grouped.items() if len(fps) > 1}
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            for rec in records:
                if rec.external_key in conflicts and not any(i.code == "DUPLICATE_CONFLICT" for i in rec.issues):
                    rec.issues.append(QualityIssue(code="DUPLICATE_CONFLICT", field="external_key", message="同页同一外部键出现不同内容，整组隔离"))
                if rec.issues:
                    self._quarantine(conn, rec, run, batch, now, stats, errors)
                    continue
                savepoint = f"record_{uuid.uuid4().hex}"
                conn.execute(f"SAVEPOINT {savepoint}")
                try:
                    action, _, _ = self._save_record(conn, rec, run, batch, now)
                except RecordRejected as exc:
                    conn.execute(f"ROLLBACK TO {savepoint}")
                    conn.execute(f"RELEASE {savepoint}")
                    rec.issues.extend(exc.issues)
                    self._quarantine(conn, rec, run, batch, now, stats, errors)
                    continue
                else:
                    conn.execute(f"RELEASE {savepoint}")
                if action == "duplicate":
                    stats["duplicate_count"] += 1
                elif action == "stale":
                    stats["stale_count"] += 1
                else:
                    stats["success_count"] += 1
                    stats[f"{action}_count"] += 1
                stats["warning_count"] += len(rec.warnings)
            new_watermark = max(filter(None, [run.get("watermark"), watermark]), default=None)
            done = next_cursor is None
            assignments = ",".join(f"{key}={key}+?" for key in STATS)
            conn.execute(
                f"""UPDATE pipeline_runs SET {assignments}, next_cursor=?, watermark=?, stream_done=? WHERE id=?""",
                (*[stats[key] for key in STATS], next_cursor, new_watermark, int(done), run["id"]),
            )
            conn.execute(
                f"""UPDATE pipeline_batches SET status='succeeded', cursor_after=?, attempts=?, {assignments},
                   error_history_json=?, finished_at=?, duration_ms=? WHERE id=?""",
                (next_cursor, attempts, *[stats[key] for key in STATS], canonical_json(history), now,
                 _elapsed_ms(batch["started_at"]), batch["id"]),
            )
            if run["mode"] in {"full", "incremental"}:
                request = run.get("request") or json.loads(run.get("request_json") or "{}")
                conn.execute(
                    """INSERT INTO pipeline_checkpoints
                    (org_id,source_id,record_type,cursor,watermark,filter_start,filter_end,last_run_id,last_success_at,version,state_json)
                    VALUES (?,?,?,?,?,?,?,?,?,1,?) ON CONFLICT(org_id,source_id,record_type) DO UPDATE SET
                    cursor=excluded.cursor,watermark=excluded.watermark,filter_start=excluded.filter_start,
                    filter_end=excluded.filter_end,last_run_id=excluded.last_run_id,last_success_at=excluded.last_success_at,
                    version=pipeline_checkpoints.version+1,state_json=excluded.state_json""",
                    (run["org_id"], run["source_id"], run["record_type"], next_cursor, new_watermark,
                     request.get("since"), request.get("until"), run["id"], now,
                     canonical_json({"complete": done, "last_batch_id": batch["id"]})),
                )
            conn.commit()
            return BatchOutcome(stats=stats, errors=errors)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def list_runs(
        self, org_id: str, *, source_id: str | None = None, status: str | None = None,
        record_type: str | None = None, limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses, params = ["org_id=?"], [org_id]
        for column, value in (("source_id", source_id), ("status", status), ("record_type", record_type)):
            if value:
                clauses.append(f"{column}=?")
                params.append(value)
        params.append(max(1, min(200, limit)))
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM pipeline_runs WHERE {' AND '.join(clauses)} ORDER BY started_at DESC,id DESC LIMIT ?", params
            ).fetchall()
            return [_decode(row, "request_json") for row in rows]
        finally:
            conn.close()

    def run_detail(self, run_id: str, org_id: str) -> dict[str, Any] | None:
        run = self.get_run(run_id, org_id)
        if not run:
            return None
        conn = self._connect()
        try:
            batches = conn.execute(
                "SELECT * FROM pipeline_batches WHERE run_id=? AND org_id=? ORDER BY sequence", (run_id, org_id)
            ).fetchall()
            run["batches"] = [_decode(row, "error_history_json") for row in batches]
            return run
        finally:
            conn.close()

    def list_quarantine(
        self, org_id: str, *, source_id: str | None = None, status: str = "quarantined",
        run_id: str | None = None, limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses, params = ["org_id=?"], [org_id]
        for column, value in (("source_id", source_id), ("status", status), ("last_run_id", run_id)):
            if value:
                clauses.append(f"{column}=?")
                params.append(value)
        params.append(max(1, min(200, limit)))
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM pipeline_quarantine WHERE {' AND '.join(clauses)} ORDER BY last_seen_at DESC LIMIT ?", params
            ).fetchall()
            return [_decode(row, "errors_json", "normalized_json") for row in rows]
        finally:
            conn.close()

    def get_quarantine(self, quarantine_id: str, org_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM pipeline_quarantine WHERE id=? AND org_id=?", (quarantine_id, org_id)
            ).fetchone()
            data = _decode(row, "errors_json", "normalized_json")
            if data:
                data["raw"] = json.loads(data.pop("raw_json"))
            return data
        finally:
            conn.close()

    def resolve_quarantine(self, quarantine_id: str, org_id: str, run_id: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """UPDATE pipeline_quarantine SET status='resolved', resolved_at=?, resolved_run_id=?,
                   resolution_note='隔离记录重试成功' WHERE id=? AND org_id=? AND status='quarantined'""",
                (utc_now(), run_id, quarantine_id, org_id),
            )
            conn.commit()
        finally:
            conn.close()

    def list_records(
        self, org_id: str, *, source_id: str | None = None, record_type: str | None = None,
        company_id: str | None = None, limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses, params = ["org_id=?"], [org_id]
        for column, value in (("source_id", source_id), ("record_type", record_type), ("company_id", company_id)):
            if value:
                clauses.append(f"{column}=?")
                params.append(value)
        params.append(max(1, min(200, limit)))
        conn = self._connect()
        try:
            rows = conn.execute(
                f"""SELECT id,org_id,source_id,record_type,external_key,company_key,company_id,observed_at,
                    fingerprint,payload_json,warnings_json,status,first_seen_at,last_seen_at,last_run_id
                    FROM pipeline_records WHERE {' AND '.join(clauses)} ORDER BY last_seen_at DESC LIMIT ?""", params
            ).fetchall()
            return [_decode(row, "payload_json", "warnings_json") for row in rows]
        finally:
            conn.close()

    def source_status(self, org_id: str, source_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
        ids = list(source_ids or [])
        clauses, params = ["org_id=?"], [org_id]
        if ids:
            clauses.append(f"source_id IN ({','.join('?' for _ in ids)})")
            params.extend(ids)
        conn = self._connect()
        try:
            rows = conn.execute(
                f"""SELECT source_id,record_type,COUNT(*) AS runs,
                    SUM(read_count) AS read_count,SUM(success_count) AS success_count,
                    SUM(failed_count) AS failed_count,SUM(duplicate_count) AS duplicate_count,
                    SUM(quarantined_count) AS quarantined_count,SUM(duration_ms) AS duration_ms,
                    MAX(started_at) AS last_started_at
                    FROM pipeline_runs WHERE {' AND '.join(clauses)} GROUP BY source_id,record_type""", params
            ).fetchall()
            latest = conn.execute(
                """SELECT r.* FROM pipeline_runs r JOIN (
                    SELECT source_id,record_type,MAX(
                      (CASE WHEN status='running' THEN '9' ELSE '0' END) ||
                      COALESCE(finished_at,started_at) || id
                    ) AS marker FROM pipeline_runs
                    WHERE org_id=? GROUP BY source_id,record_type) x
                    ON r.source_id=x.source_id AND r.record_type=x.record_type
                    AND (CASE WHEN r.status='running' THEN '9' ELSE '0' END) ||
                        COALESCE(r.finished_at,r.started_at) || r.id=x.marker
                    WHERE r.org_id=?""", (org_id, org_id)
            ).fetchall()
            checkpoints = conn.execute("SELECT * FROM pipeline_checkpoints WHERE org_id=?", (org_id,)).fetchall()
            quarantines = conn.execute(
                "SELECT source_id,record_type,COUNT(*) AS n FROM pipeline_quarantine WHERE org_id=? AND status='quarantined' GROUP BY source_id,record_type",
                (org_id,),
            ).fetchall()
        finally:
            conn.close()
        latest_map = {(r["source_id"], r["record_type"]): r for r in latest}
        cp_map = {(r["source_id"], r["record_type"]): dict(r) for r in checkpoints}
        q_map = {(r["source_id"], r["record_type"]): r["n"] for r in quarantines}
        output = []
        for row in rows:
            item = dict(row)
            key = (item["source_id"], item["record_type"])
            last = latest_map.get(key)
            item["latest_run"] = _decode(last, "request_json") if last else None
            item["checkpoint"] = cp_map.get(key)
            item["quarantine_open"] = q_map.get(key, 0)
            item["state"] = (
                "running" if last and last["status"] == "running"
                else "degraded" if (last and last["status"] != "succeeded") or item["quarantine_open"]
                else "healthy"
            )
            output.append(item)
        return output

    def verify_run(self, run_id: str, org_id: str) -> dict[str, Any] | None:
        run = self.get_run(run_id, org_id)
        if not run:
            return None
        conn = self._connect()
        try:
            record_rows = conn.execute(
                """SELECT DISTINCT v.record_id,r.id AS present_id FROM pipeline_record_versions v
                   LEFT JOIN pipeline_records r ON r.id=v.record_id AND r.org_id=v.org_id
                   WHERE v.run_id=? AND v.org_id=?""", (run_id, org_id)
            ).fetchall()
            targets = conn.execute(
                "SELECT record_id,target_table,target_key FROM pipeline_record_targets "
                "WHERE run_id=? AND org_id=?",
                (run_id, org_id),
            ).fetchall()
            # 记录归属：last_run_id 仍是本次运行，才谈得上「值对不对」；被后续运行
            # 覆盖过的记录只核对目标行是否存在（按指标名 upsert，后写覆盖是设计行为）
            owned = {
                row["id"]: row["payload_json"]
                for row in conn.execute(
                    "SELECT id,payload_json FROM pipeline_records WHERE org_id=? AND last_run_id=? AND id IN "
                    "(SELECT record_id FROM pipeline_record_targets WHERE run_id=? AND org_id=?)",
                    (org_id, run_id, run_id, org_id),
                ).fetchall()
            }
            # 同一目标键可能被多次运行先后写入（按指标名 upsert，后写覆盖是设计行为）。
            # 只有「本运行是最后一次写它」时才谈得上值对不对，否则算被后续运行取代。
            # 台账表按运行累积行，这里只取与本运行目标键相关的写入者，避免随历史线性变慢。
            latest_writer: dict[tuple[str, str], str] = {}
            for row in conn.execute(
                """SELECT t.target_table,t.target_key,t.run_id
                   FROM pipeline_record_targets t
                   JOIN (SELECT DISTINCT target_table,target_key FROM pipeline_record_targets
                         WHERE org_id=? AND run_id=?) k
                     ON k.target_table=t.target_table AND k.target_key=t.target_key
                   WHERE t.org_id=?
                   ORDER BY t.created_at, t.rowid""",
                (org_id, run_id, org_id),
            ):
                latest_writer[(row["target_table"], row["target_key"])] = row["run_id"]
            expectations: dict[tuple[str, str], list[str]] = {}
            for target in targets:
                payload = owned.get(target["record_id"])
                if payload:
                    expectations.setdefault(
                        (target["target_table"], target["target_key"]), []
                    ).append(payload)
            found_counts = {name: 0 for name in sorted(TARGET_TABLES)}
            expected_counts = {name: 0 for name in sorted(TARGET_TABLES)}
            missing: list[dict[str, str]] = []
            mismatched: list[dict[str, str]] = []
            superseded = 0
            present = self._present_target_keys(conn, org_id, targets)
            for target in targets:
                table = target["target_table"]
                if table not in TARGET_TABLES:
                    missing.append({"table": table, "id": target["target_key"], "reason": "unknown table"})
                    continue
                expected_counts[table] += 1
                if target["target_key"] in present.get(table, ()):
                    found_counts[table] += 1
                    if latest_writer.get((table, target["target_key"])) != run_id:
                        superseded += 1
                        continue
                    expected_payloads = expectations.get((table, target["target_key"]))
                    if not expected_payloads:
                        superseded += 1
                        continue
                    mismatched.extend(
                        self._target_value_drift(conn, target, expected_payloads, org_id)
                    )
                else:
                    missing.append({"table": table, "id": target["target_key"]})
            source_records = conn.execute(
                "SELECT COUNT(*) AS n FROM pipeline_records WHERE org_id=? AND source_id=? AND record_type=?",
                (org_id, run["source_id"], run["record_type"]),
            ).fetchone()["n"]
            missing_records = [r["record_id"] for r in record_rows if not r["present_id"]]
            return {
                "run_id": run_id, "verified": not missing and not missing_records and not mismatched,
                "canonical_records_in_run": len(record_rows), "missing_records": missing_records,
                "expected_targets": expected_counts, "verified_targets": found_counts,
                "missing_targets": missing[:100], "mismatched_targets": mismatched[:100],
                "superseded_targets": superseded,
                "current_source_record_count": source_records,
                "run_status": run["status"], "quarantined_count": run["quarantined_count"],
                "stale_records": run.get("stale_count", 0),
            }
        finally:
            conn.close()

    @staticmethod
    def _present_target_keys(
        conn: sqlite3.Connection, org_id: str, targets: Iterable[sqlite3.Row]
    ) -> dict[str, set[str]]:
        """一次查完本运行涉及的业务行，避免每个目标一次 SELECT。

        表名只来自 TARGET_TABLES 白名单，键值全部走参数绑定；IN 列表分块以避开
        SQLite 变量上限（默认 999）。
        """
        by_table: dict[str, set[str]] = {}
        for target in targets:
            table = target["target_table"]
            if table in TARGET_TABLES:
                by_table.setdefault(table, set()).add(target["target_key"])
        present: dict[str, set[str]] = {}
        for table, keys in by_table.items():
            values = list(keys)
            found: set[str] = set()
            for offset in range(0, len(values), 500):
                chunk = values[offset : offset + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT id FROM {table} WHERE org_id=? AND id IN ({placeholders})",
                    (org_id, *chunk),
                ).fetchall()
                found.update(row["id"] for row in rows)
            present[table] = found
        return present

    @staticmethod
    def _target_value_drift(
        conn: sqlite3.Connection,
        target: sqlite3.Row,
        payload_jsons: list[str],
        org_id: str,
    ) -> list[dict[str, str]]:
        """目标行存在还不够：值与报告期也得对得上，否则核验只是复述计数。

        同一目标键可能被同一次运行里的多条记录先后写入（例如两个报告期落同一指标），
        库内值只要与其中任一条记录相符就不算漂移；都不符才报。
        """
        payloads: list[dict[str, Any]] = []
        for raw in payload_jsons:
            try:
                payloads.append(json.loads(raw or "{}"))
            except json.JSONDecodeError:
                continue
        if not payloads:
            return []
        table, key = target["target_table"], target["target_key"]
        drift: list[dict[str, str]] = []
        if table == "financial_metrics":
            row = conn.execute(
                "SELECT name,value,as_of FROM financial_metrics WHERE id=? AND org_id=?",
                (key, org_id),
            ).fetchone()
            if row is None:
                return []
            name = row["name"]
            actual = float(row["value"] or 0)
            candidates: list[tuple[float, str | None]] = []
            for payload in payloads:
                expected = {
                    str(m["name"]): m["value"]
                    for m in payload.get("metrics") or []
                    if "name" in m
                }
                if name in expected:
                    candidates.append((float(expected[name]), payload.get("period")))
            if not candidates:
                return []
            # 期望报告期存在时，库内报告期为空同样算漂移：被清空的期间不能算「对上了」
            if any(
                float(value) == actual
                and (
                    not period
                    or (row["as_of"] and str(row["as_of"])[:10] == str(period)[:10])
                )
                for value, period in candidates
            ):
                return []
            expected_value, expected_period = candidates[-1]
            if float(expected_value) != actual:
                drift.append(
                    {
                        "table": table,
                        "id": key,
                        "reason": f"值不符：库内 {row['value']} 期望 {expected_value}",
                    }
                )
            elif expected_period and (
                not row["as_of"] or str(row["as_of"])[:10] != str(expected_period)[:10]
            ):
                drift.append(
                    {
                        "table": table,
                        "id": key,
                        "reason": f"报告期不符：库内 {row['as_of']} 期望 {expected_period}",
                    }
                )
        elif table == "entities_relations":
            row = conn.execute(
                "SELECT src,dst FROM entities_relations WHERE id=?", (key,)
            ).fetchone()
            if row is None:
                return []
            pairs = [
                (
                    (payload.get("source") or {}).get("name"),
                    (payload.get("target") or {}).get("name"),
                )
                for payload in payloads
            ]
            if any(
                (not src or row["src"] == src) and (not dst or row["dst"] == dst)
                for src, dst in pairs
            ):
                return []
            source_name, target_name = pairs[-1]
            if source_name and row["src"] != source_name:
                drift.append(
                    {"table": table, "id": key, "reason": f"src 不符：库内 {row['src']} 期望 {source_name}"}
                )
            if target_name and row["dst"] != target_name:
                drift.append(
                    {
                        "table": table,
                        "id": key,
                        "reason": f"dst 不符：库内 {row['dst']} 期望 {target_name}",
                    }
                )
        return drift
