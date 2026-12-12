from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import yaml

from bizatlas.config import get_settings
from bizatlas.pipeline.errors import UnknownSource
from bizatlas.pipeline.models import RecordType

# 配置校验与连接器工厂共用这一份清单，避免「文档支持、加载即拒」这类漂移。
KNOWN_ADAPTERS = ("json_file", "csv_file", "xml_file", "http_json")


@dataclass(frozen=True)
class SourceSpec:
    id: str
    name: str
    adapter: str
    datasets: dict[str, dict[str, Any]]
    enabled: bool = True
    batch_size: int = 100
    max_attempts: int = 3
    backoff_seconds: float = 0.25
    max_backoff_seconds: float = 8.0
    timeout_seconds: float = 12.0
    options: dict[str, Any] = field(default_factory=dict)
    base_dir: Path = field(default_factory=Path.cwd)

    def dataset(self, record_type: str | RecordType) -> dict[str, Any]:
        kind = RecordType(record_type).value
        try:
            return self.datasets[kind]
        except KeyError as exc:
            raise UnknownSource(f"数据源 {self.id} 未配置 {kind} 数据集") from exc


class PipelineRegistry:
    """读取独立的管道运行配置；原有供应商注册与健康检查保持不变。"""

    def __init__(self, sources: Iterable[SourceSpec]) -> None:
        values = list(sources)
        self._sources = {s.id: s for s in values}
        if len(self._sources) != len(values):
            raise ValueError("数据源 id 必须唯一")

    @classmethod
    def load(cls, path: str | Path | None = None) -> "PipelineRegistry":
        config_path = Path(path or get_settings().bizatlas_pipeline_config)
        if not config_path.exists():
            return cls([])
        with config_path.open(encoding="utf-8") as f:
            data = yaml.safe_load(f)
            if data is None:
                data = {}
        if not isinstance(data, dict) or not isinstance(data.get("sources", []), list):
            raise ValueError("管道配置必须是包含 sources 列表的 YAML 对象")
        specs: list[SourceSpec] = []
        for item in data.get("sources", []):
            if not isinstance(item, dict) or not str(item.get("id") or "").strip():
                raise ValueError("每个数据源都必须有非空 id")
            datasets: dict[str, dict[str, Any]] = {}
            for kind, value in (item.get("datasets") or {}).items():
                RecordType(kind)
                datasets[kind] = {"path": value} if isinstance(value, str) else dict(value or {})
            adapter = str(item.get("adapter") or "").strip()
            if adapter not in KNOWN_ADAPTERS:
                raise ValueError(f"数据源 {item['id']} 使用未知 adapter: {adapter!r}")
            known = {
                "id", "name", "adapter", "enabled", "datasets", "batch_size",
                "max_attempts", "backoff_seconds", "max_backoff_seconds", "timeout_seconds",
            }
            options = {**dict(item.get("options") or {}), **{k: v for k, v in item.items() if k not in known}}
            specs.append(
                SourceSpec(
                    id=str(item["id"]).strip(),
                    name=str(item.get("name") or item["id"]),
                    adapter=adapter,
                    datasets=datasets,
                    enabled=bool(item.get("enabled", True)),
                    batch_size=max(1, min(1000, int(item.get("batch_size", 100)))),
                    max_attempts=max(1, min(10, int(item.get("max_attempts", 3)))),
                    backoff_seconds=max(0.0, float(item.get("backoff_seconds", 0.25))),
                    max_backoff_seconds=max(0.0, float(item.get("max_backoff_seconds", 8.0))),
                    timeout_seconds=max(0.1, float(item.get("timeout_seconds", 12.0))),
                    options=options,
                    base_dir=config_path.resolve().parent,
                )
            )
        return cls(specs)

    def list(self, *, enabled_only: bool = False) -> list[SourceSpec]:
        values = sorted(self._sources.values(), key=lambda s: s.id)
        return [s for s in values if s.enabled or not enabled_only]

    def get(self, source_id: str) -> SourceSpec:
        try:
            return self._sources[source_id]
        except KeyError as exc:
            raise UnknownSource(f"未知数据源: {source_id}") from exc
