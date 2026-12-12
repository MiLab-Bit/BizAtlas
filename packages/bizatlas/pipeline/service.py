from __future__ import annotations

from typing import Any

from bizatlas.pipeline.errors import SourceDisabled, UnknownSource
from bizatlas.pipeline.models import RecordType
from bizatlas.pipeline.runner import RECORD_ORDER, SyncRunner
from bizatlas.pipeline.sources import PipelineRegistry
from bizatlas.pipeline.store import STATS, PipelineStore


class PipelineService:
    def __init__(
        self,
        *,
        registry: PipelineRegistry | None = None,
        store: PipelineStore | None = None,
        runner: SyncRunner | None = None,
    ) -> None:
        self.registry = registry or PipelineRegistry.load()
        self.store = store or PipelineStore()
        self.runner = runner or SyncRunner(self.store)

    def sync(
        self,
        *,
        org_id: str,
        source_id: str | None = None,
        record_type: str | None = None,
        mode: str = "incremental",
        start: str | None = None,
        end: str | None = None,
        idempotency_key: str | None = None,
        batch_size: int | None = None,
        max_attempts: int | None = None,
        resume_run_id: str | None = None,
    ) -> dict[str, Any]:
        if resume_run_id:
            previous = self.store.get_run(resume_run_id, org_id)
            if not previous:
                raise ValueError("同步任务不存在或不属于当前组织")
            spec = self.registry.get(previous["source_id"])
            run = self.runner.run(
                spec, previous["record_type"], org_id=org_id, resume_run_id=resume_run_id,
            )
            return {"runs": [run], "errors": [], "summary": self._summary([run], [])}
        if source_id:
            spec = self.registry.get(source_id)
            if not spec.enabled:
                raise SourceDisabled(f"数据源 {source_id} 已停用")
            specs = [spec]
        else:
            specs = self.registry.list(enabled_only=True)
        if record_type:
            RecordType(record_type)
        if not specs:
            raise UnknownSource("没有已启用的数据源，请检查管道配置")
        return self.runner.run_many(
            specs, org_id=org_id, source_id=source_id, record_type=record_type,
            mode=mode, start=start, end=end, idempotency_key=idempotency_key,
            batch_size=batch_size, max_attempts=max_attempts,
        )

    @staticmethod
    def _summary(runs: list[dict[str, Any]], errors: list[dict[str, str]]) -> dict[str, Any]:
        result = {key: sum(int(run.get(key, 0)) for run in runs) for key in (*STATS, "duration_ms", "batch_count")}
        result.update(
            run_count=len(runs), error_count=len(errors),
            ok=not errors and all(run["status"] == "succeeded" for run in runs),
        )
        return result

    def sources(self, org_id: str) -> list[dict[str, Any]]:
        specs = self.registry.list()
        states = {
            (s["source_id"], s["record_type"]): s
            for s in self.store.source_status(org_id, [s.id for s in specs])
        }
        output = []
        for spec in specs:
            streams = []
            for kind in RECORD_ORDER:
                if kind not in spec.datasets:
                    continue
                empty = {
                    "source_id": spec.id, "record_type": kind, "runs": 0,
                    "read_count": 0, "success_count": 0, "failed_count": 0,
                    "duplicate_count": 0, "quarantined_count": 0, "duration_ms": 0,
                    "latest_run": None, "checkpoint": None, "quarantine_open": 0,
                }
                stream = {**empty, **states.get((spec.id, kind), {})}
                if not spec.enabled:
                    stream["state"] = "disabled"
                elif not stream["runs"]:
                    stream["state"] = "never_run"
                streams.append(stream)
            output.append({
                "id": spec.id, "name": spec.name, "adapter": spec.adapter,
                "enabled": spec.enabled, "record_types": list(spec.datasets),
                "batch_size": spec.batch_size, "max_attempts": spec.max_attempts,
                "streams": streams,
            })
        return output

    def retry_quarantine(self, quarantine_id: str, org_id: str) -> dict[str, Any]:
        quarantine = self.store.get_quarantine(quarantine_id, org_id)
        if not quarantine:
            raise ValueError("隔离记录不存在或不属于当前组织")
        spec = self.registry.get(quarantine["source_id"])
        run = self.runner.retry_quarantine(quarantine_id, org_id=org_id, spec=spec)
        current = self.store.get_quarantine(quarantine_id, org_id)
        return {"run": run, "quarantine": current}
