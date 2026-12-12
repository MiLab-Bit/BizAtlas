"""在干净进程里跑三个 fixture × 两种报告，输出 JSON 快照。

为什么单独起进程：规则目录 `content/rules/custom_pilot.yaml` 在测试过程中会被
NL 编译器反复 seed（同名规则越积越多），同进程内先跑别的用例再拍快照，Top 风险点
会被 pilot 规则挤占，金样随执行顺序漂移。子进程 + 独立临时目录可复现。
"""
from __future__ import annotations

import json

from bizatlas.data.db import init_db
from bizatlas.orchestrator.analyze import generate_credit_report, generate_onepager_report
from bizatlas.tenancy.context import tenant_scope

FIXTURES = ["healthy", "risky", "defaulted"]


def main() -> None:
    init_db()
    out: dict[str, dict] = {}
    with tenant_scope("org-legacy"):
        _collect(out)
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))


def _collect(out: dict[str, dict]) -> None:
    for fixture in FIXTURES:
        one = generate_onepager_report(fixture)
        credit = generate_credit_report(fixture)
        out[fixture] = {
            "onepager": {
                "status": one["status"],
                "status_label": one["status_label"],
                "analysis_title": one["analysis_title"],
                "markdown": one["markdown"],
                "payload": one["onepager"],
            },
            "credit": {
                "status": credit["status"],
                "status_label": credit["status_label"],
                "analysis_title": credit["analysis_title"],
                "payload": credit["credit"],
            },
        }


if __name__ == "__main__":
    main()
