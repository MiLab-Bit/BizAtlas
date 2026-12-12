"""错误输出卫生：对外不回显内部异常原文，任务 id 每次唯一。"""
from __future__ import annotations

from bizatlas.contracts.models import AnalyzeRequest
from bizatlas.data.db import init_db
from bizatlas.orchestrator.analyze import run_analyze


def test_task_id_is_unique_per_run():
    init_db()
    a = run_analyze(AnalyzeRequest(company_id="risky", intent="gen_report"))
    b = run_analyze(AnalyzeRequest(company_id="risky", intent="gen_report"))
    assert a["task_id"] != b["task_id"]
    assert a["task_id"].startswith("local-")
    assert a["task_id"] != f"local-{a['company']['id']}"
