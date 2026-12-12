#!/usr/bin/env python3
"""离线端到端验证：实际执行管道并查询目标表，而非 mock 落库结果。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "packages"), str(ROOT / "apps")]


def main() -> int:
    parser = argparse.ArgumentParser(description="BizAtlas 数据管道端到端验证")
    parser.add_argument("--db", default=str(ROOT / "data" / "pipeline_verification.sqlite"))
    parser.add_argument("--org", default="org-pipeline-verification")
    parser.add_argument("--config", default=str(ROOT / "content" / "pipeline" / "sources.yaml"))
    args = parser.parse_args()

    # 验证脚本永不访问 LLM；业务库显式隔离，不能误写 .env 指向的生产库。
    os.environ["BIZATLAS_DB_PATH"] = str(Path(args.db).resolve())
    os.environ["LLM_API_KEY"] = ""
    os.environ["LLM_API_BASE"] = ""
    os.environ["BIZATLAS_PIPELINE_CONFIG"] = str(Path(args.config).resolve())

    from bizatlas.config import get_settings
    from bizatlas.contracts.models import AnalyzeRequest
    from bizatlas.data.db import get_connection
    from bizatlas.orchestrator.analyze import generate_onepager_report, run_analyze
    from bizatlas.pipeline.errors import SourceError
    from bizatlas.pipeline.models import Page, stable_id
    from bizatlas.pipeline.runner import SyncRunner
    from bizatlas.pipeline.service import PipelineService
    from bizatlas.pipeline.sources import PipelineRegistry
    from bizatlas.pipeline.store import PipelineStore
    from bizatlas.tenancy.context import tenant_scope

    get_settings.cache_clear()
    store = PipelineStore(args.db)
    store.initialize()
    registry = PipelineRegistry.load(args.config)
    sync = SyncRunner(store, sleep=lambda _: None, random_value=lambda: 0)
    service = PipelineService(registry=registry, store=store, runner=sync)
    checks: dict[str, bool] = {}
    try:
        full = service.sync(
            org_id=args.org, mode="full", idempotency_key="verification-full-v1",
        )
        assert full["summary"]["read_count"] == 21, full["summary"]
        assert full["summary"]["success_count"] == 15, full["summary"]
        assert full["summary"]["quarantined_count"] == 4, full["summary"]
        checks["full_sync_and_quality_quarantine"] = True

        conn = get_connection(args.db)
        try:
            company = conn.execute(
                "SELECT id FROM companies WHERE org_id=? AND name=?",
                (args.org, "星桥智能制造股份有限公司"),
            ).fetchone()
            assert company is not None
            company_id = company["id"]
            metrics = {
                row["name"]: row["value"] for row in conn.execute(
                    "SELECT name,value FROM financial_metrics WHERE org_id=? AND company_id=?",
                    (args.org, company_id),
                )
            }
            assert metrics["营业收入"] == 260_000_000
            assert metrics["资产负债率"] == 0.435
            assert metrics["产能利用率"] == 0.81
            assert metrics["员工人数"] == 325
            target_count = conn.execute(
                "SELECT (SELECT COUNT(*) FROM companies WHERE org_id=?) + "
                "(SELECT COUNT(*) FROM financial_metrics WHERE org_id=?) + "
                "(SELECT COUNT(*) FROM entities_relations WHERE org_id=?)",
                (args.org, args.org, args.org),
            ).fetchone()[0]
        finally:
            conn.close()
        checks["actual_business_rows_and_units"] = True

        verifications = [store.verify_run(run["id"], args.org) for run in full["runs"]]
        assert all(v and v["verified"] for v in verifications), verifications
        checks["target_verification_api_logic"] = True

        replay = service.sync(
            org_id=args.org, mode="full", idempotency_key="verification-full-v1",
        )
        assert [r["id"] for r in replay["runs"]] == [r["id"] for r in full["runs"]]
        assert all(r.get("idempotent_replay") for r in replay["runs"])
        conn = get_connection(args.db)
        try:
            after_replay = conn.execute(
                "SELECT (SELECT COUNT(*) FROM companies WHERE org_id=?) + "
                "(SELECT COUNT(*) FROM financial_metrics WHERE org_id=?) + "
                "(SELECT COUNT(*) FROM entities_relations WHERE org_id=?)",
                (args.org, args.org, args.org),
            ).fetchone()[0]
        finally:
            conn.close()
        assert after_replay == target_count
        checks["idempotent_replay_without_duplicate_rows"] = True

        outage = replace(registry.get("demo_outage"), enabled=True)
        failure = sync.run_many(
            [outage, registry.get("demo_beta")], org_id=args.org,
            mode="full", idempotency_key="verification-source-outage-v1",
        )
        assert any(r["source_id"] == "demo_outage" and r["status"] == "failed" for r in failure["runs"])
        assert any(r["source_id"] == "demo_beta" and r["status"] == "succeeded" for r in failure["runs"])
        checks["single_source_failure_isolation"] = True

        resume_spec = replace(
            registry.get("demo_outage"), id="verification_resume", name="断点恢复验证",
            enabled=True, options={"path": "unused.json"},
        )

        class FailAfterFirst:
            def read_page(self, request):
                if request.cursor is None:
                    return Page([{
                        "record_id": "resume-a", "name": "恢复甲公司", "updated_at": "2026-01-01",
                    }], "next", "2026-01-01")
                raise SourceError("simulated page interruption")

        class SecondPage:
            def read_page(self, request):
                assert request.cursor == "next"
                return Page([{
                    "record_id": "resume-b", "name": "恢复乙公司", "updated_at": "2026-01-02",
                }], None, "2026-01-02")

        resume_key = "verification-resume-v1"
        resume_id = stable_id("run", args.org, resume_spec.id, "company", resume_key, length=32)
        existing = store.get_run(resume_id, args.org)
        if not existing:
            interrupted = sync.run(
                resume_spec, "company", org_id=args.org, mode="full",
                idempotency_key=resume_key, connector=FailAfterFirst(),
            )
            assert interrupted["status"] == "failed_partial" and interrupted["read_count"] == 1
            resumed = sync.run(
                resume_spec, "company", org_id=args.org,
                resume_run_id=interrupted["id"], connector=SecondPage(),
            )
        elif existing["status"] == "succeeded":
            resumed = existing
        else:
            resumed = sync.run(
                resume_spec, "company", org_id=args.org,
                resume_run_id=resume_id, connector=SecondPage(),
            )
        assert resumed["status"] == "succeeded" and resumed["read_count"] == 2
        assert resumed["duplicate_count"] == 0
        checks["checkpoint_resume_without_replay"] = True

        alpha = registry.get("demo_alpha")
        before = store.get_checkpoint(args.org, alpha.id, "financial")
        ranged = sync.run(
            alpha, "financial", org_id=args.org, mode="range",
            start="2025-04-01", end="2025-04-01", idempotency_key="verification-range-v1",
        )
        after = store.get_checkpoint(args.org, alpha.id, "financial")
        assert ranged["read_count"] == 1 and ranged["duplicate_count"] == 1
        assert before["watermark"] == after["watermark"]
        assert before["last_run_id"] == after["last_run_id"]
        checks["range_resync_preserves_incremental_checkpoint"] = True

        with tenant_scope(args.org):
            analysis = run_analyze(AnalyzeRequest(
                company_id=company_id, options={"skip_polish": True, "include_stress": False},
            ))
            assert analysis["metrics_count"] >= 10 and analysis["graph"]["edges"]
            report = generate_onepager_report(company_id, confirm_export=False)
            assert report["report_id"]
        checks["existing_risk_analysis_and_report"] = True

        output = {
            "ok": True, "checks": checks, "database": str(Path(args.db).resolve()),
            "org_id": args.org, "company_id": company_id,
            "quarantine_open": len(store.list_quarantine(args.org)),
            "full_sync": full["summary"], "resume_run_id": resumed["id"],
            "risk": analysis["summary"], "report_id": report["report_id"],
        }
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI 输出失败原因并返回非零，不能假报验证通过
        print(json.dumps({
            "ok": False, "checks": checks,
            "error": {"type": type(exc).__name__, "message": str(exc)},
            "database": str(Path(args.db).resolve()),
        }, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
