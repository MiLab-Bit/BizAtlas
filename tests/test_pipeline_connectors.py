from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from bizatlas.pipeline.connectors import (
    CSVFileConnector,
    HTTPJSONConnector,
    JSONFileConnector,
    build_connector,
    parse_timestamp,
    records_watermark,
)
from bizatlas.pipeline.errors import RetryableSourceError, SchemaDriftError, SourceError
from bizatlas.pipeline.models import PageRequest
from bizatlas.pipeline.sources import SourceSpec


def spec(tmp_path: Path, adapter="json_file", **options) -> SourceSpec:
    return SourceSpec(
        id="source", name="Source", adapter=adapter,
        datasets={"company": dict(options.pop("dataset", {}) or {})},
        options=options, base_dir=tmp_path, timeout_seconds=1,
    )


def make_http_connector(source: SourceSpec, transport=None) -> HTTPJSONConnector:
    return HTTPJSONConnector(source, "company", transport=transport)


def test_parse_timestamp_supports_timezone_epoch_and_chinese_dates():
    assert parse_timestamp("2026-01-02T08:30:00+08:00") == "2026-01-02T00:30:00+00:00"
    assert parse_timestamp("20260102") == "2026-01-02T00:00:00+00:00"
    assert parse_timestamp(20260102) == "2026-01-02T00:00:00+00:00"
    assert parse_timestamp("2026年1月2日") == "2026-01-02T00:00:00+00:00"
    assert parse_timestamp(1767225600000) == "2026-01-01T00:00:00+00:00"
    assert parse_timestamp(1767225600) == "2026-01-01T00:00:00+00:00"
    assert parse_timestamp("not-a-date") is None
    assert parse_timestamp(True) is None


def test_records_watermark_uses_max_and_ignores_invalid():
    assert records_watermark([
        {"updatedAt": "2026-01-01"}, {"change_time": "2026-01-03"}, {"updated_at": "bad"},
    ]) == "2026-01-03T00:00:00+00:00"


def test_json_list_paginates_and_filters_inclusive_window(tmp_path):
    path = tmp_path / "data.json"
    path.write_text(json.dumps({"company": [
        {"id": 1, "name": "A", "updated_at": "2025-12-31"},
        {"id": 2, "name": "B", "updated_at": "2026-01-01"},
        {"id": 3, "name": "C", "updated_at": "2026-01-02"},
        {"id": 4, "name": "bad timestamp", "updated_at": "bad"},
    ]}), encoding="utf-8")
    connector = JSONFileConnector(spec(tmp_path, path="data.json"), "company")
    request = PageRequest(limit=1, since="2026-01-01", until="2026-01-02")
    first = connector.read_page(request)
    assert [r["id"] for r in first.records] == [2]
    assert first.next_cursor
    second = connector.read_page(PageRequest(**{**request.__dict__, "cursor": first.next_cursor}))
    assert [r["id"] for r in second.records] == [3]
    third = connector.read_page(PageRequest(**{**request.__dict__, "cursor": second.next_cursor}))
    assert [r["id"] for r in third.records] == [4]  # 损坏时间不能被过滤层静默丢弃
    assert third.next_cursor is None


def test_json_explicit_pages_and_empty_terminal_page(tmp_path):
    (tmp_path / "pages.json").write_text(json.dumps(
        {"unexpected": "root"}
    ), encoding="utf-8")
    with pytest.raises(SchemaDriftError):
        JSONFileConnector(spec(tmp_path, path="pages.json"), "company").read_page(PageRequest())

    (tmp_path / "pages.json").write_text(json.dumps({"company": {"pages": [
        {"records": [{"name": "A"}]}, {"items": [{"name": "B"}]},
    ]}}), encoding="utf-8")
    connector = JSONFileConnector(spec(tmp_path, path="pages.json"), "company")
    first = connector.read_page(PageRequest(limit=100))
    assert first.records[0]["name"] == "A" and first.next_cursor == '{"page":1}'
    second = connector.read_page(PageRequest(cursor=first.next_cursor))
    assert second.records[0]["name"] == "B" and second.next_cursor is None


def test_file_schema_drift_and_missing_source_are_classified(tmp_path):
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    with pytest.raises(SchemaDriftError):
        JSONFileConnector(spec(tmp_path, path="bad.json"), "company").read_page(PageRequest())
    with pytest.raises(RetryableSourceError):
        JSONFileConnector(spec(tmp_path, path="missing.json"), "company").read_page(PageRequest())
    (tmp_path / "bad.json").write_text('{"company":[{"name":"A"}, 1]}', encoding="utf-8")
    with pytest.raises(SchemaDriftError):
        JSONFileConnector(spec(tmp_path, path="bad.json"), "company").read_page(PageRequest())


def test_csv_bom_and_offset_pagination(tmp_path):
    (tmp_path / "companies.csv").write_bytes("﻿record_id,name,updated_at\n1,A,2026-01-01\n2,B,2026-01-02\n".encode())
    connector = CSVFileConnector(spec(tmp_path, "csv_file", path="companies.csv"), "company")
    first = connector.read_page(PageRequest(limit=1))
    assert first.records == [{"record_id": "1", "name": "A", "updated_at": "2026-01-01"}]
    assert first.next_cursor == '{"offset":1}'
    second = connector.read_page(PageRequest(cursor=first.next_cursor, limit=1))
    assert second.records[0]["name"] == "B" and second.next_cursor is None


def http_spec(tmp_path, **dataset) -> SourceSpec:
    return spec(
        tmp_path, "http_json", base_url="https://api.example.com",
        dataset={"path": "/companies", "records_path": "data.items", **dataset},
    )


def test_http_page_pagination_nested_payload_and_query_mapping(tmp_path, monkeypatch):
    monkeypatch.setattr("bizatlas.pipeline.connectors.validate_outbound_url", lambda url: url)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        page = int(request.url.params["p"])
        records = [{"name": "A", "updated_at": "2026-01-01"}] if page == 1 else [{"name": "B"}]
        return httpx.Response(200, json={"data": {"items": records}, "meta": {"total": 2}})

    connector = make_http_connector(
        http_spec(tmp_path, page_param="p", page_size_param="size", total_path="meta.total"),
        transport=httpx.MockTransport(handler),
    )
    first = connector.read_page(PageRequest(limit=1, since="2026-01-01"))
    assert first.next_cursor == '{"page":2}'
    assert calls[0].params["p"] == "1" and calls[0].params["size"] == "1"
    assert calls[0].params["since"] == "2026-01-01"
    second = connector.read_page(PageRequest(cursor=first.next_cursor, limit=1))
    assert second.records[0]["name"] == "B" and second.next_cursor is None


def test_http_offset_and_cursor_pagination(tmp_path, monkeypatch):
    monkeypatch.setattr("bizatlas.pipeline.connectors.validate_outbound_url", lambda url: url)
    offset = make_http_connector(
        http_spec(tmp_path, pagination="offset", has_more_path="more"),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": {"items": [{"name": "A"}]}, "more": True})),
    )
    page = offset.read_page(PageRequest(limit=1))
    assert page.next_cursor == '{"offset":1}'

    def cursor_handler(request):
        token = request.url.params.get("cursor")
        return httpx.Response(200, json={"data": {"items": [{"name": token or "first"}]}, "next": None if token else "opaque-2"})

    cursor = make_http_connector(
        http_spec(tmp_path, pagination="cursor", next_cursor_path="next"),
        transport=httpx.MockTransport(cursor_handler),
    )
    first = cursor.read_page(PageRequest())
    assert first.next_cursor == "opaque-2"
    assert cursor.read_page(PageRequest(cursor=first.next_cursor)).records[0]["name"] == "opaque-2"


def test_http_errors_retry_after_schema_drift_and_ssrf(tmp_path, monkeypatch):
    monkeypatch.setattr("bizatlas.pipeline.connectors.validate_outbound_url", lambda url: url)
    limited = make_http_connector(
        http_spec(tmp_path), transport=httpx.MockTransport(lambda req: httpx.Response(429, headers={"Retry-After": "2"})),
    )
    with pytest.raises(RetryableSourceError) as err:
        limited.read_page(PageRequest())
    assert err.value.retry_after == 2

    rejected = make_http_connector(http_spec(tmp_path), transport=httpx.MockTransport(lambda req: httpx.Response(400)))
    with pytest.raises(SourceError):
        rejected.read_page(PageRequest())
    malformed = make_http_connector(
        http_spec(tmp_path), transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": {}})),
    )
    with pytest.raises(SchemaDriftError):
        malformed.read_page(PageRequest())

    monkeypatch.undo()  # 恢复真实 SSRF 校验，前几个 MockTransport 用例已结束。
    private = make_http_connector(spec(
        tmp_path, "http_json", dataset={"path": "http://127.0.0.1/data", "records_path": ""},
    ))
    with pytest.raises(SourceError, match="安全校验"):
        private.read_page(PageRequest())


def test_http_secret_headers_come_from_environment(tmp_path, monkeypatch):
    monkeypatch.setattr("bizatlas.pipeline.connectors.validate_outbound_url", lambda url: url)
    monkeypatch.setenv("PIPELINE_TEST_TOKEN", "secret-value")
    seen = []

    def handler(request):
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={"data": {"items": []}})

    connector = make_http_connector(
        http_spec(tmp_path, headers={"Accept": "application/json"}, headers_env={"Authorization": "PIPELINE_TEST_TOKEN"}),
        transport=httpx.MockTransport(handler),
    )
    connector.read_page(PageRequest())
    assert seen == ["secret-value"]
    with pytest.raises(SourceError, match="非敏感"):
        make_http_connector(http_spec(tmp_path, headers={"Authorization": "hard-coded"})).read_page(PageRequest())


def test_http_transport_network_error_is_retryable(tmp_path, monkeypatch):
    monkeypatch.setattr("bizatlas.pipeline.connectors.validate_outbound_url", lambda url: url)

    def timeout(request):
        raise httpx.ReadTimeout("timeout", request=request)

    connector = make_http_connector(http_spec(tmp_path), transport=httpx.MockTransport(timeout))
    with pytest.raises(RetryableSourceError, match="网络错误"):
        connector.read_page(PageRequest())
    assert isinstance(build_connector(spec(tmp_path, path="x.json"), "company"), JSONFileConnector)
