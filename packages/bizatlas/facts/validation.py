"""证据契约校验：把「事实被原文支持」变成可机械检查的条件。

校验项只判「偏移是否成立、文本是否对得上、时间与原文是否一致」，不做语义蕴含的
断言。返回错误码列表，空列表表示通过。
"""

from __future__ import annotations

import hashlib

from bizatlas.facts.timex import find_dates


def _contains(outer: list[int] | tuple[int, int] | None, inner: list[int] | None) -> bool:
    """inner 是否完全落在 outer 内（用于字段证据必须被事实证据覆盖）。"""
    return bool(outer and inner and outer[0] <= inner[0] and inner[1] <= outer[1])


def validate_candidate(document: dict, candidate: dict) -> list[str]:
    """校验单条候选：偏移、触发词、字段证据覆盖、时间与原文一致。"""
    errors: list[str] = []
    text = document["text"]
    trigger = candidate.get("trigger_span")
    if not (isinstance(trigger, list) and len(trigger) == 2 and 0 <= trigger[0] < trigger[1] <= len(text)):
        return ["invalid_trigger_offset"]
    if candidate.get("trigger_text") != text[slice(*trigger)]:
        errors.append("trigger_text_offset_mismatch")
    if candidate["decision"] != "accept":
        return errors
    fact = candidate.get("fact")
    if not fact:
        return errors + ["accepted_candidate_without_fact"]
    evidence = fact.get("evidence_spans", [])
    for span in evidence:
        if not (isinstance(span, list) and len(span) == 2 and 0 <= span[0] < span[1] <= len(text)):
            errors.append("invalid_evidence_offset")
    for field, span in fact.get("field_evidence", {}).items():
        if span is not None:
            if not (isinstance(span, list) and len(span) == 2 and 0 <= span[0] < span[1] <= len(text)):
                errors.append(f"invalid_field_offset:{field}")
            elif not any(_contains(outer, span) for outer in evidence):
                errors.append(f"field_not_covered:{field}")
    subject_span = fact.get("field_evidence", {}).get("subject")
    if subject_span and text[slice(*subject_span)] != fact.get("subject"):
        errors.append("subject_evidence_does_not_equal_normalized_subject")
    event_time = fact.get("event_time", {})
    span = event_time.get("span")
    source = text[slice(*span)] if span else None
    if span and source != event_time.get("text"):
        errors.append("time_text_offset_mismatch")
    if event_time.get("value") is not None:
        if not span:
            errors.append("normalized_time_without_evidence")
        else:
            parsed = find_dates(source)
            if event_time.get("precision") == "range":
                expected = [event_time["value"]["start"], event_time["value"]["end"]]
                if len(parsed) < 2 or [parsed[0].value, parsed[1].value] != expected:
                    errors.append("time_value_evidence_mismatch")
            elif len(parsed) != 1 or parsed[0].value != event_time.get("value"):
                errors.append("time_value_evidence_mismatch")
    elif span and event_time.get("precision") != "relative":
        errors.append("null_time_with_unexplained_evidence")
    publication = fact.get("publication_date", {})
    if publication.get("source") == "source_metadata" and publication.get("value") != document.get(
        "published_at"
    ):
        errors.append("publication_metadata_mismatch")
    if fact.get("source_id") != document.get("id"):
        errors.append("source_id_mismatch")
    return sorted(set(errors))


def validate_document(document: dict, prediction: dict) -> list[str]:
    """校验整篇抽取结果：正文哈希与逐条候选。"""
    errors: list[str] = []
    expected_hash = hashlib.sha256(document["text"].encode("utf-8")).hexdigest()
    if prediction.get("audit", {}).get("text_sha256") != expected_hash:
        errors.append("document_hash_mismatch")
    for candidate in prediction.get("candidates", []):
        for error in validate_candidate(document, candidate):
            errors.append(f"{candidate.get('candidate_id')}:{error}")
    return sorted(set(errors))
