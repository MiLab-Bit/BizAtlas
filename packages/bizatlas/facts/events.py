"""把抽取结果收敛成产品可直接消费的风险事实。

- `extract_facts`：只返回「判定为接受且通过证据校验」的事实，每条都带原文片段；
- `to_company_events`：把事实映射为 company_events 的 (event, value, as_of) 语义，
  由调用方决定归属公司与是否落库——此处不做主体匹配，避免把同名不同主体串账。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from bizatlas.facts.extractor import Config, extract
from bizatlas.facts.validation import validate_candidate, validate_document

# 事件大类 → 产品侧事件名（与 content/rules、content/fixtures 的既有措辞保持一致）
EVENT_LABELS: dict[str, str] = {
    "enforcement": "执行案件",
    "bankruptcy": "破产",
    "litigation": "诉讼",
    "judgment": "判决",
    "administrative_penalty": "行政处罚",
    "regulatory_measure": "监管措施",
    "investigation": "立案调查",
    "share_freeze": "股权冻结",
    "debt_default": "债务违约",
}


@dataclass(frozen=True)
class RiskFact:
    """一条被原文支持的风险事实。"""

    source_id: str
    subject: str
    event: str
    status: str
    event_time: str | None
    precision: str | None
    publication_date: str | None
    evidence: tuple[str, ...]
    evidence_spans: tuple[tuple[int, int], ...]
    trigger_text: str
    candidate_id: str
    extractor_version: str

    def as_event_row(self) -> dict[str, Any]:
        """映射成 company_events 的字段语义（不含归属公司，由调用方补）。"""
        return {
            "event": self.event,
            "value": self.status,
            "as_of": (self.event_time or "")[:10] or None,
            "source": f"fact:{self.source_id}",
            "evidence": self.evidence[0] if self.evidence else "",
        }


def _to_fact(document: dict, candidate: dict, version: str) -> RiskFact:
    fact = candidate["fact"]
    text = document["text"]
    spans = tuple(tuple(span) for span in fact.get("evidence_spans") or ())
    event_time = fact.get("event_time") or {}
    publication = fact.get("publication_date") or {}
    return RiskFact(
        source_id=str(fact.get("source_id") or document.get("id") or ""),
        subject=str(fact.get("subject") or ""),
        event=EVENT_LABELS.get(str(fact.get("event_type")), str(fact.get("event_type"))),
        status=str(fact.get("status") or ""),
        event_time=event_time.get("value") if isinstance(event_time.get("value"), str) else None,
        precision=event_time.get("precision"),
        publication_date=publication.get("value"),
        evidence=tuple(text[slice(*span)] for span in spans),
        evidence_spans=spans,
        trigger_text=str(candidate.get("trigger_text") or ""),
        candidate_id=str(candidate.get("candidate_id") or ""),
        extractor_version=version,
    )


def extract_with_audit(document: dict, config: Config | None = None) -> dict[str, Any]:
    """返回抽取器的原始输出（含 reject/review 候选与审计信息），便于排查误判。"""
    return extract(document, config or Config())


def extract_facts(
    document: dict,
    config: Config | None = None,
    *,
    validate: bool = True,
) -> list[RiskFact]:
    """抽取并只保留接受且通过证据校验的事实；文档级校验失败时返回空列表。

    `document` 需含 `id`、`text`，可选 `published_at`、`document_date`。
    校验失败不抛异常：调用方通过 `validate_document` 单独查原因。
    """
    cfg = config or Config()
    result = extract(document, cfg)
    if validate and validate_document(document, result):
        return []
    facts: list[RiskFact] = []
    for candidate in result.get("candidates", []):
        if candidate.get("decision") != "accept":
            continue
        if validate and validate_candidate(document, candidate):
            continue
        facts.append(_to_fact(document, candidate, cfg.version))
    return facts


def to_company_events(
    facts: list[RiskFact], company_name: str
) -> list[dict[str, Any]]:
    """按主体名过滤并映射为事件行；名字需完全一致，不做模糊匹配。"""
    target = company_name.strip()
    return [fact.as_event_row() for fact in facts if fact.subject.strip() == target]
