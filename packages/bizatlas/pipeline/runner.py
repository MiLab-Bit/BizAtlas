from __future__ import annotations

import random
import re
import time
from datetime import datetime
from typing import Any, Callable, Iterable

from bizatlas.pipeline.connectors import SourceConnector, build_connector, parse_timestamp
from bizatlas.pipeline.errors import (
    PipelineConflict,
    RetryableSourceError,
    SchemaDriftError,
    SourceDisabled,
)
from bizatlas.pipeline.models import Page, PageRequest, RecordType, SyncMode
from bizatlas.pipeline.normalization import RecordNormalizer
from bizatlas.pipeline.sources import SourceSpec
from bizatlas.pipeline.store import PipelineStore, utc_now

RECORD_ORDER = (
    RecordType.COMPANY.value, RecordType.FINANCIAL.value,
    RecordType.OPERATION.value, RecordType.RELATION.value,
)


def _validated_window(
    mode: str, start: str | None, end: str | None
) -> tuple[str, str | None, str | None]:
    mode = SyncMode(mode).value
    parsed_start = parse_timestamp(start) if start is not None else None
    parsed_end = parse_timestamp(end) if end is not None else None
    if isinstance(end, str) and parsed_end and re.fullmatch(r"(?:\d{4}-\d{1,2}-\d{1,2}|\d{8})", end.strip()):
        # 仅给日期时，end 表示整天；显式时分秒则不扩大用户给定范围。
        parsed_end = datetime.fromisoformat(parsed_end).replace(
            hour=23, minute=59, second=59, microsecond=999999
        ).isoformat()
    if start is not None and parsed_start is None or end is not None and parsed_end is None:
        raise ValueError("start/end 必须是合法日期时间")
    if bool(parsed_start) != bool(parsed_end):
        raise ValueError("指定范围重同步必须同时提供 start 和 end")
    if parsed_start and parsed_end and parsed_start > parsed_end:
        raise ValueError("start 不能晚于 end")
    if mode == SyncMode.RANGE.value and not parsed_start:
        raise ValueError("range 模式必须提供 start 和 end")
    if mode != SyncMode.RANGE.value and (parsed_start or parsed_end):
        raise ValueError("start/end 仅用于 range 模式")
    return mode, parsed_start, parsed_end


class SyncRunner:
    def __init__(
        self,
        store: PipelineStore,
        *,
        connector_factory: Callable[..., SourceConnector] = build_connector,
        sleep: Callable[[float], None] = time.sleep,
        random_value: Callable[[], float] = random.random,
    ) -> None:
        self.store = store
        self.connector_factory = connector_factory
        self.sleep = sleep
        self.random_value = random_value

    def _delay(self, exc: RetryableSourceError, attempt: int, spec: SourceSpec) -> float:
        exponential = min(spec.max_backoff_seconds, spec.backoff_seconds * (2 ** (attempt - 1)))
        jitter = exponential * 0.2 * self.random_value()
        if exc.retry_after is not None:
            return min(spec.max_backoff_seconds, max(0.0, exc.retry_after))
        return min(spec.max_backoff_seconds, exponential + jitter)

    def _read_page(
        self,
        connector: SourceConnector,
        request: PageRequest,
        spec: SourceSpec,
        batch: dict[str, Any],
        max_attempts: int,
    ) -> tuple[Page, list[dict[str, Any]]]:
        history: list[dict[str, Any]] = []
        for attempt in range(1, max_attempts + 1):
            try:
                page = connector.read_page(request)
                if not isinstance(page, Page) or not isinstance(page.records, list):
                    raise SchemaDriftError("分页响应必须是 Page 且 records 必须是列表")
                if page.next_cursor is not None and page.next_cursor == request.cursor:
                    raise SchemaDriftError("数据源返回了重复 next_cursor，已停止以防止死循环")
                if page.watermark is not None and parse_timestamp(page.watermark) is None:
                    raise SchemaDriftError(f"分页 watermark 不是合法时间: {page.watermark!r}")
                return page, history
            except (RetryableSourceError, TimeoutError, ConnectionError) as exc:
                retryable = exc if isinstance(exc, RetryableSourceError) else RetryableSourceError(str(exc))
                history.append({
                    "attempt": attempt, "at": utc_now(), "code": retryable.code,
                    "message": " ".join(str(exc).split())[:1000],
                })
                self.store.record_attempt(batch["id"], history)
                if attempt >= max_attempts:
                    raise retryable from exc
                self.sleep(self._delay(retryable, attempt, spec))
            except Exception as exc:
                history.append({
                    "attempt": attempt, "at": utc_now(),
                    "code": getattr(exc, "code", type(exc).__name__.upper()),
                    "message": " ".join(str(exc).split())[:1000],
                })
                self.store.record_attempt(batch["id"], history)
                raise
        raise AssertionError("unreachable")

    def run(
        self,
        spec: SourceSpec,
        record_type: str,
        *,
        org_id: str,
        mode: str = SyncMode.INCREMENTAL.value,
        start: str | None = None,
        end: str | None = None,
        idempotency_key: str | None = None,
        batch_size: int | None = None,
        max_attempts: int | None = None,
        resume_run_id: str | None = None,
        connector: SourceConnector | None = None,
        max_pages: int = 10000,
    ) -> dict[str, Any]:
        kind = RecordType(record_type).value
        mode = SyncMode(mode).value
        if not spec.enabled:
            raise SourceDisabled(f"数据源 {spec.id} 已停用")
        spec.dataset(kind)
        mode, start, end = _validated_window(mode, start, end)
        normalizer = RecordNormalizer(spec)

        if resume_run_id:
            previous = self.store.get_run(resume_run_id, org_id)
            if not previous:
                raise ValueError("同步任务不存在或不属于当前组织")
            if previous["source_id"] != spec.id or previous["record_type"] != kind:
                raise ValueError("恢复任务与数据源/记录类型不匹配")
            if previous["status"] == "succeeded" and previous["stream_done"]:
                return {**previous, "idempotent_replay": True}
            checkpoint = self.store.get_checkpoint(org_id, spec.id, kind)
            if (
                previous["mode"] in {"full", "incremental"} and checkpoint
                and checkpoint["last_run_id"] != previous["id"]
                and checkpoint["last_success_at"] > previous["started_at"]
            ):
                raise PipelineConflict(
                    "checkpoint 已由较新的任务推进，请基于最新 checkpoint 新建同步，勿恢复旧任务",
                    run_id=checkpoint["last_run_id"],
                )
            run = self.store.resume_run(resume_run_id, org_id)
            mode = run["mode"]
            request = dict(run["request"])
        else:
            checkpoint = self.store.get_checkpoint(org_id, spec.id, kind) if mode == SyncMode.INCREMENTAL.value else None
            initial_cursor = checkpoint.get("cursor") if checkpoint else None
            if mode == SyncMode.INCREMENTAL.value:
                effective_since = (
                    checkpoint.get("filter_start") if initial_cursor else checkpoint.get("watermark")
                ) if checkpoint else None
                effective_until = checkpoint.get("filter_end") if initial_cursor else None
            else:
                effective_since, effective_until = start, end
            request = {
                "since": effective_since, "until": effective_until,
                "batch_size": max(1, min(1000, batch_size or spec.batch_size)),
                "max_attempts": max(1, min(10, max_attempts or spec.max_attempts)),
            }
            run, replay = self.store.start_run(
                org_id=org_id, source_id=spec.id, record_type=kind, mode=mode,
                request=request, idempotency_key=idempotency_key,
                initial_watermark=checkpoint.get("watermark") if checkpoint else None,            )
            if replay:
                return {**run, "idempotent_replay": True}
        cursor = run.get("next_cursor")
        seen_cursors = {cursor} if cursor else set()
        successful_pages = 0
        while not run.get("stream_done"):
            batch = self.store.start_batch(run, cursor)
            history: list[dict[str, Any]] = []
            try:
                if connector is None:
                    connector = self.connector_factory(spec, kind)
                page_request = PageRequest(
                    cursor=cursor, limit=int(run["request"]["batch_size"]),
                    since=run["request"].get("since"), until=run["request"].get("until"), mode=mode,
                )
                page, history = self._read_page(
                    connector, page_request, spec, batch, int(run["request"].get("max_attempts", spec.max_attempts))
                )
                if page.next_cursor and page.next_cursor in seen_cursors:
                    raise SchemaDriftError("数据源分页游标形成循环，本页未提交")
                if successful_pages >= max_pages:
                    raise SchemaDriftError(f"超过 max_pages={max_pages}，本页未提交")
                normalized = [normalizer.normalize(spec.id, kind, raw) for raw in page.records]
                self.store.commit_batch(
                    run=run, batch=batch, records=normalized, next_cursor=page.next_cursor,
                    watermark=page.watermark, attempts=len(history) + 1, history=history,
                )
            except Exception as exc:  # noqa: BLE001 - 单源失败落状态，由 run_many 隔离其他源
                self.store.fail_batch(batch, exc, history)
                return self.store.get_run(run["id"], org_id) or run
            successful_pages += 1
            if page.next_cursor:
                seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor
            run = self.store.get_run(run["id"], org_id) or run
        return self.store.finish_run(run["id"], org_id)

    def run_many(
        self,
        specs: Iterable[SourceSpec],
        *,
        org_id: str,
        source_id: str | None = None,
        record_type: str | None = None,
        mode: str = SyncMode.INCREMENTAL.value,
        start: str | None = None,
        end: str | None = None,
        idempotency_key: str | None = None,
        batch_size: int | None = None,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        mode, start, end = _validated_window(mode, start, end)
        runs: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for spec in specs:
            if source_id and spec.id != source_id:
                continue
            kinds = [RecordType(record_type).value] if record_type else [k for k in RECORD_ORDER if k in spec.datasets]
            for kind in kinds:
                key = f"{idempotency_key}:{spec.id}:{kind}" if idempotency_key else None
                try:
                    run = self.run(
                        spec, kind, org_id=org_id, mode=mode, start=start, end=end,
                        idempotency_key=key, batch_size=batch_size, max_attempts=max_attempts,
                    )
                    runs.append(run)
                except Exception as exc:  # noqa: BLE001 - 保证单源配置/读取故障不中断其他源
                    errors.append({
                        "source_id": spec.id, "record_type": kind,
                        "code": getattr(exc, "code", None) or type(exc).__name__.upper(), "message": str(exc),
                    })
        summary = {key: sum(int(run.get(key, 0)) for run in runs) for key in (
            "read_count", "success_count", "failed_count", "duplicate_count", "quarantined_count",
            "inserted_count", "updated_count", "stale_count", "duration_ms", "batch_count",
        )}
        summary["run_count"] = len(runs)
        summary["error_count"] = len(errors) + sum(bool(run.get("error_code")) for run in runs)
        summary["ok"] = not errors and all(run["status"] == "succeeded" for run in runs)
        return {"runs": runs, "errors": errors, "summary": summary}

    def retry_quarantine(
        self, quarantine_id: str, *, org_id: str, spec: SourceSpec
    ) -> dict[str, Any]:
        quarantine = self.store.get_quarantine(quarantine_id, org_id)
        if not quarantine:
            raise ValueError("隔离记录不存在或不属于当前组织")
        if quarantine["status"] != "quarantined":
            raise ValueError("仅 quarantined 状态可重试")
        kind = quarantine["record_type"]
        spec.dataset(kind)
        request = {"since": None, "until": None, "batch_size": 1, "max_attempts": 1}
        run, _ = self.store.start_run(
            org_id=org_id, source_id=spec.id, record_type=kind, mode=SyncMode.REPAIR.value, request=request,
        )
        batch = self.store.start_batch(run, None)
        try:
            record = RecordNormalizer(spec).normalize(spec.id, kind, quarantine["raw"])
            self.store.commit_batch(
                run=run, batch=batch, records=[record], next_cursor=None,
                watermark=record.observed_at, attempts=1, history=[],
            )
        except Exception as exc:  # noqa: BLE001
            self.store.fail_batch(batch, exc, [])
            return self.store.get_run(run["id"], org_id) or run
        # 是否算解决由入库路径自己判定：记录合格入库时会把隔离行标 resolved，
        # 仍不合格则重新隔离同一行。运行状态 succeeded 只说明流程跑完，不代表记录合格，
        # 这里再补一次 resolve 会把「重试仍然失败」的记录误标成已解决。
        return self.store.finish_run(run["id"], org_id)
