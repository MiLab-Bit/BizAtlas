"""中文风险文书事实抽取：日期归一、主体绑定、证据偏移与事件映射。

样例取自 45618 实测产物的 dev 集（虚构企业、虚构事件，仅作算法诊断）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from bizatlas.facts import Config, extract_facts, extract_with_audit
from bizatlas.facts.events import to_company_events
from bizatlas.facts.timex import chinese_number, find_dates
from bizatlas.facts.validation import validate_candidate, validate_document

FIXTURE = Path(__file__).parent / "fixtures" / "facts" / "documents.json"


@pytest.fixture(scope="module")
def documents() -> dict[str, dict]:
    rows = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return {row["id"]: row for row in rows}


def test_chinese_numerals() -> None:
    assert chinese_number("二〇二四") == 2024
    assert chinese_number("十四") == 14
    assert chinese_number("三十一") == 31


def test_date_precision_and_invalid_date() -> None:
    day = find_dates("二〇二四年十月十四日")[0]
    assert (day.value, day.precision, day.valid) == ("2024-10-14", "day", True)

    month = find_dates("2024 年6 月")[0]
    assert (month.value, month.precision) == ("2024-06", "month")

    impossible = find_dates("2024年2月30日")[0]
    assert impossible.value is None
    assert impossible.error == "impossible_date"


def test_extraction_is_deterministic(documents: dict[str, dict]) -> None:
    document = documents["dev_alias_control"]
    assert extract_with_audit(document) == extract_with_audit(document)


def test_alias_resolves_to_full_name(documents: dict[str, dict]) -> None:
    facts = extract_facts(documents["dev_alias_control"])
    assert [f.event for f in facts] == ["立案调查"]
    assert facts[0].subject == "宁川智控股份有限公司"
    assert facts[0].status == "under_investigation"
    assert facts[0].event_time == "2024-05-06"


def test_proposed_penalty_is_not_final(documents: dict[str, dict]) -> None:
    facts = extract_facts(documents["dev_modality_proposed"])
    assert len(facts) == 1
    assert facts[0].event == "行政处罚"
    assert facts[0].status == "advance_notice"
    result = extract_with_audit(documents["dev_modality_proposed"])
    event_time = result["candidates"][0]["fact"]["event_time"]
    assert event_time["role"] == "notice_date"


def test_evidence_spans_are_verbatim(documents: dict[str, dict]) -> None:
    for document in documents.values():
        for fact in extract_facts(document):
            assert fact.evidence
            for piece in fact.evidence:
                assert piece in document["text"]
            for start, end in fact.evidence_spans:
                assert document["text"][start:end] == document["text"][start:end]


def test_validation_rejects_tampered_offset(documents: dict[str, dict]) -> None:
    document = documents["dev_alias_control"]
    result = extract_with_audit(document)
    candidate = json.loads(json.dumps(result["candidates"][0]))
    assert validate_candidate(document, candidate) == []

    candidate["trigger_span"] = [0, 2]
    assert "trigger_text_offset_mismatch" in validate_candidate(document, candidate)


def test_document_hash_mismatch_is_reported(documents: dict[str, dict]) -> None:
    document = dict(documents["dev_alias_control"])
    result = extract_with_audit(document)
    assert validate_document(document, result) == []

    tampered = dict(document, text=document["text"] + "（截断）")
    assert "document_hash_mismatch" in validate_document(tampered, result)


def test_only_accepted_candidates_become_facts(documents: dict[str, dict]) -> None:
    document = documents["dev_alias_control"]
    result = extract_with_audit(document)
    accepted = [c for c in result["candidates"] if c["decision"] == "accept"]
    assert len(extract_facts(document)) == len(accepted)


def test_config_gates_are_hosted_on_result(documents: dict[str, dict]) -> None:
    result = extract_with_audit(documents["dev_alias_control"], Config(version="v-test"))
    assert result["extractor_version"] == "v-test"
    assert all(c["extractor_version"] == "v-test" for c in result["candidates"])


def test_to_company_events_maps_and_filters(documents: dict[str, dict]) -> None:
    facts = extract_facts(documents["dev_alias_control"])
    rows = to_company_events(facts, "宁川智控股份有限公司")
    assert rows == [
        {
            "event": "立案调查",
            "value": "under_investigation",
            "as_of": "2024-05-06",
            "source": f"fact:{documents['dev_alias_control']['id']}",
            "evidence": facts[0].evidence[0],
        }
    ]
    assert to_company_events(facts, "别家公司") == []
