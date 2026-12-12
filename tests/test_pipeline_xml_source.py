"""XML 快照源：工商/涉诉数据常见 XML 交付，读入后应与 JSON 源同构。"""

from __future__ import annotations

from pathlib import Path

import pytest
from bizatlas.pipeline.connectors import build_connector
from bizatlas.pipeline.errors import SchemaDriftError
from bizatlas.pipeline.models import PageRequest
from bizatlas.pipeline.sources import SourceSpec


def _spec(tmp_path: Path, *, datasets: dict | None = None) -> SourceSpec:
    return SourceSpec(
        id="xmlsrc",
        name="xmlsrc",
        adapter="xml_file",
        datasets=datasets or {"financial": {}},
        options={"path": "data.xml"},
        base_dir=tmp_path,
        batch_size=100,
        max_attempts=1,
        backoff_seconds=0,
    )


def _write(tmp_path: Path, body: str) -> None:
    (tmp_path / "data.xml").write_text(body, encoding="utf-8")


def test_flat_records_with_attributes(tmp_path):
    _write(
        tmp_path,
        """<?xml version="1.0" encoding="UTF-8"?>
        <records>
          <record>
            <record_id>f1</record_id>
            <company_name>甲公司</company_name>
            <period>2025-12-31</period>
            <revenue>100</revenue>
          </record>
          <record>
            <record_id>f2</record_id>
            <company_name>乙公司</company_name>
            <period>2025-12-31</period>
            <revenue>80</revenue>
          </record>
        </records>""",
    )
    page = build_connector(_spec(tmp_path), "financial").read_page(PageRequest(limit=10))
    assert [row["record_id"] for row in page.records] == ["f1", "f2"]
    assert page.records[0]["revenue"] == "100", "文本原样保留，类型交给标准化环节"


def test_sectioned_document_selects_record_type(tmp_path):
    _write(
        tmp_path,
        """<data>
          <financial>
            <item><record_id>f1</record_id><revenue>100</revenue></item>
          </financial>
          <company>
            <item><record_id>c1</record_id><name>甲公司</name></item>
          </company>
        </data>""",
    )
    spec = _spec(tmp_path, datasets={"financial": {}, "company": {}})
    page = build_connector(spec, "financial").read_page(PageRequest(limit=10))
    assert page.records == [{"record_id": "f1", "revenue": "100"}]

    company_page = build_connector(spec, "company").read_page(PageRequest(limit=10))
    assert company_page.records == [{"record_id": "c1", "name": "甲公司"}]


def test_attributes_become_fields(tmp_path):
    _write(
        tmp_path,
        """<records>
          <record id="f1" company_name="甲公司"><revenue>100</revenue></record>
        </records>""",
    )
    page = build_connector(_spec(tmp_path), "financial").read_page(PageRequest(limit=10))
    assert page.records[0] == {"id": "f1", "company_name": "甲公司", "revenue": "100"}


def test_namespace_prefix_is_stripped(tmp_path):
    _write(
        tmp_path,
        """<ns:records xmlns:ns="urn:demo">
          <ns:record><ns:record_id>f1</ns:record_id><ns:revenue>100</ns:revenue></ns:record>
        </ns:records>""",
    )
    page = build_connector(_spec(tmp_path), "financial").read_page(PageRequest(limit=10))
    assert page.records == [{"record_id": "f1", "revenue": "100"}]


def test_broken_xml_raises_schema_drift(tmp_path):
    _write(tmp_path, "<records><record></records>")
    with pytest.raises(SchemaDriftError):
        build_connector(_spec(tmp_path), "financial").read_page(PageRequest(limit=10))


def test_missing_file_is_retryable(tmp_path):
    from bizatlas.pipeline.errors import RetryableSourceError

    with pytest.raises(RetryableSourceError):
        build_connector(_spec(tmp_path), "financial").read_page(PageRequest(limit=10))


def test_xml_source_syncs_end_to_end(tmp_path, monkeypatch):
    """光能读还不够：XML 路要能一路标准化、落库、过核验、留版本。"""
    from bizatlas.config import get_settings
    from bizatlas.pipeline.runner import SyncRunner
    from bizatlas.pipeline.store import PipelineStore

    monkeypatch.setenv("BIZATLAS_DB_PATH", str(tmp_path / "xml.sqlite"))
    get_settings.cache_clear()
    store = PipelineStore(tmp_path / "xml.sqlite")
    store.initialize()

    _write(
        tmp_path,
        """<records>
          <record>
            <record_id>f1</record_id>
            <company_name>甲公司</company_name>
            <period>2025-12-31</period>
            <revenue>100</revenue>
            <updated_at>2026-02-01</updated_at>
          </record>
        </records>""",
    )
    run = SyncRunner(store).run(_spec(tmp_path), "financial", org_id="org-xml", mode="full")
    result = store.verify_run(run["id"], "org-xml")
    assert result["verified"] is True
    assert result["verified_targets"]["financial_metrics"] == 1

    conn = store._connect()
    try:
        company = conn.execute(
            "SELECT id,name FROM companies WHERE org_id='org-xml'"
        ).fetchone()
        assert company["name"] == "甲公司"
        history = store.metric_history("org-xml", company["id"], "营业收入")
    finally:
        conn.close()
    assert [item["value"] for item in history] == [100]


def test_container_with_metadata_is_still_unwrapped(tmp_path):
    """<records total="2"> 这类容器带属性时也必须能摊平，否则整份快照读不出来。"""
    _write(
        tmp_path,
        """<records total="2">
          <record><record_id>f1</record_id><revenue>100</revenue></record>
          <record><record_id>f2</record_id><revenue>80</revenue></record>
        </records>""",
    )
    page = build_connector(_spec(tmp_path), "financial").read_page(PageRequest(limit=10))
    assert [row["record_id"] for row in page.records] == ["f1", "f2"]


def test_data_wrapping_sections_is_not_flattened(tmp_path):
    """<data><company>… 是分节文档，不是记录容器，别被 data 键误导。"""
    _write(
        tmp_path,
        """<response>
          <data>
            <financial><item><record_id>f1</record_id><revenue>100</revenue></item></financial>
          </data>
        </response>""",
    )
    page = build_connector(_spec(tmp_path), "financial").read_page(PageRequest(limit=10))
    assert page.records == [{"record_id": "f1", "revenue": "100"}]


def _write_many(tmp_path: Path, count: int) -> None:
    body = "".join(
        f"<record><record_id>f{index}</record_id><revenue>{index}</revenue>"
        f"<updated_at>2026-02-01</updated_at></record>"
        for index in range(count)
    )
    _write(tmp_path, f"<records>{body}</records>")


def test_streaming_pages_cover_every_record_in_order(tmp_path):
    """顺序流读不许漏条、不许乱序：分页结果必须是整份文档的滑动窗口。"""
    _write_many(tmp_path, 1234)
    connector = build_connector(_spec(tmp_path), "financial")
    collected: list[str] = []
    page = connector.read_page(PageRequest(limit=100))
    while True:
        collected.extend(row["record_id"] for row in page.records)
        if not page.next_cursor:
            break
        page = connector.read_page(PageRequest(cursor=page.next_cursor, limit=100))
    assert collected == [f"f{index}" for index in range(1234)]


def test_streaming_replays_same_page_on_retry(tmp_path):
    """提交失败会重放同一页；流只能前进，所以重放必须原样返回且不推进。"""
    _write_many(tmp_path, 300)
    connector = build_connector(_spec(tmp_path), "financial")
    first = connector.read_page(PageRequest(limit=100))
    replay = connector.read_page(PageRequest(limit=100))
    assert replay.records == first.records
    assert replay.next_cursor == first.next_cursor
    second = connector.read_page(PageRequest(cursor=first.next_cursor, limit=100))
    assert second.records[0]["record_id"] == "f100", "重放不能把游标往后带"


def test_streaming_resumes_from_cursor_with_fresh_connector(tmp_path):
    """恢复任务时是新连接器，要能从游标处重新定位。"""
    _write_many(tmp_path, 500)
    connector = build_connector(_spec(tmp_path), "financial")
    page = connector.read_page(PageRequest(limit=50))
    resumed = build_connector(_spec(tmp_path), "financial").read_page(
        PageRequest(cursor=page.next_cursor, limit=50)
    )
    assert resumed.records[0]["record_id"] == "f50"


def test_streaming_honours_time_window(tmp_path):
    """流读的游标是「过滤后第几条」，窗口过滤后翻页不能错位。"""
    body = "".join(
        f"<record><record_id>f{index}</record_id><revenue>{index}</revenue>"
        f"<updated_at>{'2025-01-01' if index % 2 else '2026-02-01'}</updated_at></record>"
        for index in range(40)
    )
    _write(tmp_path, f"<records>{body}</records>")
    connector = build_connector(_spec(tmp_path), "financial")
    collected: list[str] = []
    page = connector.read_page(PageRequest(limit=7, since="2026-01-01T00:00:00+00:00"))
    while True:
        collected.extend(row["record_id"] for row in page.records)
        if not page.next_cursor:
            break
        page = connector.read_page(
            PageRequest(cursor=page.next_cursor, limit=7, since="2026-01-01T00:00:00+00:00")
        )
    assert collected == [f"f{index}" for index in range(0, 40, 2)]


def test_full_parse_limit_rejects_oversized_sectioned_document(tmp_path, monkeypatch):
    """分节文档仍要整份解析，超过上限必须明确报错而不是吃内存。"""
    from bizatlas.pipeline.connectors import XMLFileConnector

    monkeypatch.setattr(XMLFileConnector, "FULL_PARSE_LIMIT", 10)
    _write(
        tmp_path,
        "<data><financial><item><record_id>f1</record_id></item></financial>"
        "<company><item><record_id>c1</record_id></item></company></data>",
    )
    spec = _spec(tmp_path, datasets={"financial": {}, "company": {}})
    with pytest.raises(SchemaDriftError, match="超出整份解析上限"):
        build_connector(spec, "financial").read_page(PageRequest(limit=10))
