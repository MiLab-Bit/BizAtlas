from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from pydantic import BaseModel


class RecordType(str, Enum):
    COMPANY = "company"
    FINANCIAL = "financial"
    OPERATION = "operation"
    RELATION = "relation"


class SyncMode(str, Enum):
    FULL = "full"
    INCREMENTAL = "incremental"
    RANGE = "range"
    REPAIR = "repair"


class QualityIssue(BaseModel):
    code: str
    field: str = ""
    message: str
    severity: str = "error"


@dataclass
class NormalizedRecord:
    source_id: str
    record_type: str
    external_key: str
    payload: dict[str, Any]
    raw: dict[str, Any]
    company_key: str | None = None
    observed_at: str | None = None
    fingerprint: str = ""
    issues: list[QualityIssue] = field(default_factory=list)
    warnings: list[QualityIssue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues


@dataclass(frozen=True)
class PageRequest:
    cursor: str | None = None
    limit: int = 100
    since: str | None = None
    until: str | None = None
    mode: str = "incremental"


@dataclass
class Page:
    records: list[dict[str, Any]]
    next_cursor: str | None = None
    watermark: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class BatchOutcome:
    stats: dict[str, int]
    errors: list[dict[str, Any]] = field(default_factory=list)


def canonical_json(value: Any) -> str:
    """稳定 JSON 编码：同一业务记录在不同进程中的指纹必须一致。"""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def content_fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def stable_id(prefix: str, *parts: str, length: int = 24) -> str:
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:length]
    return f"{prefix}-{digest}"
