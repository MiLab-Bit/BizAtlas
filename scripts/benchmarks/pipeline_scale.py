"""规模基准：台账/历史表与 XML 快照在真实量级下的表现。

只测量、不改产品行为，用于确定保留策略与 XML 读取方式。
用法：

    python scripts/benchmarks/pipeline_scale.py targets      # 台账规模 → 核验耗时
    python scripts/benchmarks/pipeline_scale.py history      # 历史表 → 写入/读取/清理
    python scripts/benchmarks/pipeline_scale.py xml          # XML 解析 → 内存与首字节延迟
    python scripts/benchmarks/pipeline_scale.py all

结果受磁盘、CPU 影响，看数量级而不是绝对秒数。
"""

from __future__ import annotations

import argparse
import resource
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packages"))

from bizatlas.pipeline.store import PipelineStore  # noqa: E402


def _rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def _seed_run(conn: sqlite3.Connection) -> None:
    conn.execute(
        """INSERT INTO pipeline_runs
           (id,org_id,source_id,record_type,mode,status,request_json,request_hash,started_at,finished_at,
            read_count,success_count,failed_count,duplicate_count,quarantined_count,
            inserted_count,updated_count,stale_count,batch_count,duration_ms)
           VALUES ('run-x','o','s','financial','full','succeeded','{}','h','2026-01-01','2026-01-01',
            0,0,0,0,0,0,0,0,1,0)"""
    )
    conn.execute(
        """INSERT INTO pipeline_records (id,org_id,source_id,record_type,external_key,fingerprint,
           payload_json,raw_json,warnings_json,first_seen_at,last_seen_at,last_run_id)
           VALUES ('rec-x','o','s','financial','k','fp','{}','{}','[]','t','t','run-x')"""
    )
    conn.execute(
        """INSERT INTO pipeline_record_versions
           (id,record_id,org_id,run_id,batch_id,fingerprint,observed_at,payload_json,raw_json,is_stale,created_at)
           VALUES ('v-x','rec-x','o','run-x','b','fp','t','{}','{}',0,'t')"""
    )


def bench_targets(sizes: tuple[int, ...] = (10_000, 100_000, 500_000), run_targets: int = 1000) -> None:
    print(f"台账规模 → 核验耗时（本次运行目标数 {run_targets}）")
    for bulk in sizes:
        db = Path(tempfile.mkdtemp()) / f"targets_{bulk}.sqlite"
        store = PipelineStore(db)
        store.initialize()
        conn = store._connect()
        _seed_run(conn)
        rows = [
            (
                "rec-x",
                "o",
                "financial_metrics",
                f"m-{index}",
                "run-x" if index < run_targets else f"run-old-{index}",
                "b",
                f"2026-01-01T00:00:{index % 60:02d}",
            )
            for index in range(bulk)
        ]
        conn.executemany("INSERT INTO pipeline_record_targets VALUES (?,?,?,?,?,?,?)", rows)
        conn.commit()
        conn.close()

        started = time.perf_counter()
        result = store.verify_run("run-x", "o")
        elapsed = time.perf_counter() - started
        size = db.stat().st_size / 1024 / 1024
        print(
            f"  {bulk:>7} 行 / 库 {size:6.1f} MB  核验 {elapsed:7.3f}s  "
            f"期望目标 {result['expected_targets']['financial_metrics']}"
        )


def bench_history(total: int = 500_000) -> None:
    db = Path(tempfile.mkdtemp()) / "history.sqlite"
    store = PipelineStore(db)
    store.initialize()
    conn = store._connect()
    rows = [
        (
            f"mh-{index}",
            "o",
            f"m-{index % 5000}",
            "c-1",
            f"指标{index % 50}",
            float(index),
            "CNY",
            "2025-12-31",
            "run-1",
            "rec-1",
            f"2025-{1 + index % 12:02d}-01T00:00:00+00:00",
        )
        for index in range(total)
    ]
    started = time.perf_counter()
    conn.executemany("INSERT INTO pipeline_metric_history VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    print(f"历史表 {total} 行 写入 {time.perf_counter() - started:.2f}s 库 {db.stat().st_size / 1024 / 1024:.1f} MB")

    started = time.perf_counter()
    rows_read = store.metric_history("o", "c-1", "指标7", limit=50)
    print(f"  读某指标最近 50 版 {time.perf_counter() - started:.4f}s（{len(rows_read)} 行）")

    started = time.perf_counter()
    conn.execute("DELETE FROM pipeline_metric_history WHERE created_at < '2025-06-01'")
    conn.commit()
    left = conn.execute("SELECT COUNT(*) AS n FROM pipeline_metric_history").fetchone()["n"]
    print(f"  按时间删旧版 {time.perf_counter() - started:.2f}s，剩 {left} 行，库 {db.stat().st_size / 1024 / 1024:.1f} MB")

    started = time.perf_counter()
    conn.execute("VACUUM")
    print(f"  VACUUM {time.perf_counter() - started:.2f}s，库 {db.stat().st_size / 1024 / 1024:.1f} MB")
    conn.close()


def _write_xml(path: Path, rows: int) -> None:
    with path.open("w", encoding="utf-8") as handle:
        handle.write("<records>\n")
        for index in range(rows):
            handle.write(
                f"<record><record_id>f{index}</record_id>"
                f"<company_name>示例{index}有限公司</company_name>"
                f"<period>2025-12-31</period><revenue>{index}</revenue>"
                f"<updated_at>2026-02-01</updated_at></record>\n"
            )
        handle.write("</records>\n")


def bench_xml(sizes: tuple[int, ...] = (20_000, 100_000, 200_000)) -> None:
    from bizatlas.pipeline.connectors import build_connector
    from bizatlas.pipeline.models import PageRequest
    from bizatlas.pipeline.sources import SourceSpec

    print("XML 快照 → 首字节延迟与进程峰值内存（当前实现整份读入）")
    tmp = Path(tempfile.mkdtemp())
    for rows in sizes:
        path = tmp / f"r{rows}.xml"
        _write_xml(path, rows)
        size = path.stat().st_size / 1024 / 1024
        spec = SourceSpec(
            id="bench",
            name="bench",
            adapter="xml_file",
            datasets={"financial": {}},
            options={"path": path.name},
            base_dir=tmp,
            batch_size=500,
        )
        before = _rss_mb()
        started = time.perf_counter()
        page = build_connector(spec, "financial").read_page(PageRequest(limit=500))
        known = spec
        elapsed = time.perf_counter() - started
        print(
            f"  {rows:>7} 行 / {size:6.1f} MB  首屏 {elapsed:5.2f}s  "
            f"峰值 RSS +{_rss_mb() - before:6.0f} MB  取到 {len(page.records)} 条"
        )
        del known
        path.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description="管道规模基准")
    parser.add_argument("target", choices=["targets", "history", "xml", "all"])
    args = parser.parse_args()
    if args.target in {"targets", "all"}:
        bench_targets()
    if args.target in {"history", "all"}:
        bench_history()
    if args.target in {"xml", "all"}:
        bench_xml()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
