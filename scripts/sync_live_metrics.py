#!/usr/bin/env python
"""从实时数据源同步一家企业的财务指标（运维/批处理入口）。

用法：
    python scripts/sync_live_metrics.py --company co-xxxx --stock-code 600519
    python scripts/sync_live_metrics.py --company co-xxxx --stock-code 600519 --org org-legacy

需要 BIZATLAS_LIVE_DATA_ENABLED=true（或在 .env 中打开）。脚本自己声明租户上下文，
因为它跑在 API 之外，没有中间件帮忙绑定。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "packages"), str(ROOT)]

from bizatlas.data.live_sync import LiveDataDisabled, sync_company_metrics  # noqa: E402
from bizatlas.tenancy.context import tenant_scope  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--company", required=True, help="企业 id")
    ap.add_argument("--stock-code", default="", help="股票代码，如 600519（企业未绑定过时必填）")
    ap.add_argument("--org", default="org-legacy", help="组织 id（默认 org-legacy）")
    args = ap.parse_args()

    with tenant_scope(args.org):
        try:
            result = sync_company_metrics(
                args.company, stock_code=args.stock_code or None, org_id=args.org
            )
        except LiveDataDisabled as exc:
            print(f"未开启实时数据源：{exc}", file=sys.stderr)
            return 2
        except ValueError as exc:
            print(f"参数问题：{exc}", file=sys.stderr)
            return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
