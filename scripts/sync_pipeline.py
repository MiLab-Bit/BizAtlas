#!/usr/bin/env python3
"""多源增量管道独立入口；所有命令输出可机读 JSON。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "packages"), str(ROOT / "apps")]

from bizatlas.pipeline.errors import PipelineError  # noqa: E402
from bizatlas.pipeline.runner import SyncRunner  # noqa: E402
from bizatlas.pipeline.service import PipelineService  # noqa: E402
from bizatlas.pipeline.sources import PipelineRegistry  # noqa: E402
from bizatlas.pipeline.store import PipelineStore  # noqa: E402


def _dump(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="BizAtlas 多源异构增量数据管道")
    parser.add_argument("--db", help="SQLite 路径；默认 BIZATLAS_DB_PATH")
    parser.add_argument("--config", help="管道 YAML；默认 BIZATLAS_PIPELINE_CONFIG")
    parser.add_argument("--org", default="org-legacy", help="租户 ID（默认 org-legacy）")
    commands = parser.add_subparsers(dest="command", required=True)

    sync = commands.add_parser("sync", help="执行全量/增量/范围同步，或恢复任务")
    sync.add_argument("--source", help="数据源 ID；缺省执行所有启用源")
    sync.add_argument("--record-type", choices=["company", "financial", "operation", "relation"])
    sync.add_argument("--mode", choices=["full", "incremental", "range"], default="incremental")
    sync.add_argument("--start", help="范围起点（按源更新时间，包含边界）")
    sync.add_argument("--end", help="范围终点（包含边界）")
    sync.add_argument("--idempotency-key", help="调度批次键；重提相同请求不会重复执行")
    sync.add_argument("--batch-size", type=int)
    sync.add_argument("--max-attempts", type=int)
    sync.add_argument("--resume-run-id", help="从该任务最后提交的游标恢复")
    sync.add_argument("--verify", action="store_true", help="同步后直接核验目标业务行")
    sync.add_argument("--require-clean", action="store_true", help="有隔离/失败记录时返回退出码 3")

    status = commands.add_parser("status", help="查看数据源、游标与质量统计")
    status.add_argument("--source")

    runs = commands.add_parser("runs", help="列出同步任务")
    runs.add_argument("--source")
    runs.add_argument("--record-type", choices=["company", "financial", "operation", "relation"])
    runs.add_argument("--status", choices=["running", "succeeded", "failed", "failed_partial"])
    runs.add_argument("--limit", type=int, default=50)

    show = commands.add_parser("show", help="查看任务及每个批次的失败原因")
    show.add_argument("run_id")

    verify = commands.add_parser("verify", help="核验任务对应的真实目标存储行")
    verify.add_argument("run_id")

    quarantine = commands.add_parser("quarantine", help="查看隔离记录与原始载荷")
    quarantine.add_argument("--source")
    quarantine.add_argument("--run-id")
    quarantine.add_argument("--status", choices=["quarantined", "resolved"], default="quarantined")
    quarantine.add_argument("--limit", type=int, default=100)

    retry = commands.add_parser("retry", help="按当前映射规则重试隔离记录")
    retry.add_argument("quarantine_id")

    records = commands.add_parser("records", help="查看已标准化记录")
    records.add_argument("--source")
    records.add_argument("--record-type", choices=["company", "financial", "operation", "relation"])
    records.add_argument("--company-id")
    records.add_argument("--limit", type=int, default=100)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = PipelineStore(args.db)
    try:
        store.initialize()
        registry = PipelineRegistry.load(args.config)
        service = PipelineService(
            registry=registry, store=store, runner=SyncRunner(store),
        )
        if args.command == "sync":
            result = service.sync(
                org_id=args.org, source_id=args.source, record_type=args.record_type,
                mode=args.mode, start=args.start, end=args.end,
                idempotency_key=args.idempotency_key, batch_size=args.batch_size,
                max_attempts=args.max_attempts, resume_run_id=args.resume_run_id,
            )
            if args.verify:
                result["verification"] = [
                    store.verify_run(run["id"], args.org) for run in result["runs"]
                ]
            _dump(result)
            if not result["runs"] and not result["errors"]:
                return 2
            if result["summary"]["error_count"]:
                return 1
            if args.require_clean and (
                result["summary"]["failed_count"] or result["summary"]["quarantined_count"]
            ):
                return 3
            return 0
        if args.command == "status":
            sources = service.sources(args.org)
            if args.source:
                sources = [s for s in sources if s["id"] == args.source]
            _dump(sources)
            return 0
        if args.command == "runs":
            _dump(store.list_runs(
                args.org, source_id=args.source, record_type=args.record_type,
                status=args.status, limit=args.limit,
            ))
            return 0
        if args.command == "show":
            data = store.run_detail(args.run_id, args.org)
            if not data:
                raise ValueError("同步任务不存在或不属于当前组织")
            _dump(data)
            return 0
        if args.command == "verify":
            data = store.verify_run(args.run_id, args.org)
            if not data:
                raise ValueError("同步任务不存在或不属于当前组织")
            _dump(data)
            return 0 if data["verified"] else 1
        if args.command == "quarantine":
            _dump(store.list_quarantine(
                args.org, source_id=args.source, run_id=args.run_id,
                status=args.status, limit=args.limit,
            ))
            return 0
        if args.command == "retry":
            data = service.retry_quarantine(args.quarantine_id, args.org)
            _dump(data)
            return 0 if data["quarantine"]["status"] == "resolved" else 3
        if args.command == "records":
            _dump(store.list_records(
                args.org, source_id=args.source, record_type=args.record_type,
                company_id=args.company_id, limit=args.limit,
            ))
            return 0
    except (PipelineError, ValueError) as exc:
        _dump({"ok": False, "error": {"code": getattr(exc, "code", "INVALID_REQUEST"), "message": str(exc)}})
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
