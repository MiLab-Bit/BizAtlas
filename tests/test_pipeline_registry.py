from __future__ import annotations

import pytest
import yaml
from bizatlas.pipeline.errors import PipelineConflict, UnknownSource
from bizatlas.pipeline.service import PipelineService
from bizatlas.pipeline.sources import PipelineRegistry, SourceSpec
from bizatlas.pipeline.store import PipelineStore


def test_bundled_registry_loads_relative_paths_without_exposing_options():
    registry = PipelineRegistry.load("content/pipeline/sources.yaml")
    assert [s.id for s in registry.list()] == ["demo_alpha", "demo_beta", "demo_outage"]
    assert [s.id for s in registry.list(enabled_only=True)] == ["demo_alpha", "demo_beta"]
    alpha = registry.get("demo_alpha")
    assert alpha.base_dir.name == "pipeline"
    assert alpha.options["path"] == "alpha.json"
    with pytest.raises(UnknownSource):
        registry.get("missing")
    with pytest.raises(UnknownSource):
        registry.get("demo_beta").dataset("company")


def test_registry_rejects_duplicate_ids_unknown_adapters_and_bad_roots(tmp_path):
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({"sources": [
        {"id": "same", "adapter": "json_file", "path": "a.json"},
        {"id": "same", "adapter": "json_file", "path": "b.json"},
    ]}), encoding="utf-8")
    with pytest.raises(ValueError, match="唯一"):
        PipelineRegistry.load(path)
    path.write_text(yaml.safe_dump({"sources": [{"id": "bad", "adapter": "ftp"}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="未知 adapter"):
        PipelineRegistry.load(path)
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="sources"):
        PipelineRegistry.load(path)
    assert PipelineRegistry.load(tmp_path / "missing.yaml").list() == []


def test_service_reports_never_run_and_disabled_without_leaking_config(tmp_path):
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({"sources": [
        {"id": "ready", "adapter": "json_file", "path": "private-path.json", "datasets": {"company": {}},
         "headers_env": {"Authorization": "SECRET_ENV"}},
        {"id": "off", "adapter": "json_file", "enabled": False, "path": "off.json", "datasets": {"company": {}}},
    ]}), encoding="utf-8")
    store = PipelineStore(tmp_path / "db.sqlite")
    store.initialize()
    service = PipelineService(registry=PipelineRegistry.load(path), store=store)
    sources = service.sources("org-test")
    ready = next(s for s in sources if s["id"] == "ready")
    off = next(s for s in sources if s["id"] == "off")
    assert ready["streams"][0]["state"] == "never_run"
    assert off["streams"][0]["state"] == "disabled"
    assert "options" not in ready and "headers_env" not in str(ready)


def test_empty_registry_and_idempotency_parameter_conflict(tmp_path):
    store = PipelineStore(tmp_path / "db.sqlite")
    store.initialize()
    service = PipelineService(registry=PipelineRegistry([]), store=store)
    with pytest.raises(UnknownSource):
        service.sync(org_id="org-test")
    run, replay = store.start_run(
        org_id="org-test", source_id="s", record_type="financial", mode="range",
        request={"since": "2026-01-01", "until": "2026-01-02"}, idempotency_key="fixed",
    )
    assert not replay
    with pytest.raises(PipelineConflict):
        store.start_run(
            org_id="org-test", source_id="s", record_type="financial", mode="range",
            request={"since": "2026-02-01", "until": "2026-02-02"}, idempotency_key="fixed",
        )


def test_registry_accepts_xml_adapter_and_builds_connector(tmp_path):
    """文档写了 xml_file 就必须能从 YAML 加载，否则只能靠手工构造绕过配置校验。"""
    from bizatlas.pipeline.connectors import XMLFileConnector, build_connector

    path = tmp_path / "sources.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "sources": [
                    {
                        "id": "registry_xml",
                        "adapter": "xml_file",
                        "path": "registry.xml",
                        "datasets": {"financial": {}},
                    }
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    registry = PipelineRegistry.load(path)
    spec = registry.get("registry_xml")
    assert spec.adapter == "xml_file"
    assert isinstance(build_connector(spec, "financial"), XMLFileConnector)


def test_every_known_adapter_has_a_connector(tmp_path):
    """清单与工厂分派必须一一对应，否则又是「配置能过、运行时炸」。"""
    from bizatlas.pipeline.connectors import build_connector
    from bizatlas.pipeline.sources import KNOWN_ADAPTERS

    for adapter in KNOWN_ADAPTERS:
        spec = SourceSpec(
            id=f"probe_{adapter}",
            name=adapter,
            adapter=adapter,
            datasets={"financial": {}},
            options={"path": "data.json", "url": "https://example.com/data"},
            base_dir=tmp_path,
        )
        assert build_connector(spec, "financial") is not None
