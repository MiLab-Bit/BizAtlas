"""hermes_core.temporal — Temporal Worker 启动模板（取代各产品重复的 bootstrap）。

各产品 worker 入口缩成一行配置调用，公共逻辑（连接、重试、沙箱、线程池、run 循环）
全在此处。temporalio 为可选依赖，懒加载。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import logging
import os
from typing import Any, Callable, Iterable, Sequence

log = logging.getLogger("hermes.temporal")


def run_worker(
    workflows: Sequence[Any] | Any,
    activities: Iterable[Callable] | dict[str, Callable],
    *,
    task_queue: str | None = None,
    namespace: str | None = None,
    address: str | None = None,
    task_queue_env: str = "TEMPORAL_TASK_QUEUE",
    namespace_env: str = "TEMPORAL_NAMESPACE",
    address_env: str = "TEMPORAL_ADDRESS",
    activity_workers: int | None = None,
    passthrough_modules: Iterable[str] = (),
    connect_retries: int = 1,
    on_connect: Callable[[], None] | None = None,
) -> None:
    """阻塞运行一个 Temporal Worker。

    workflows: Workflow 类或列表（单个自动包成列表）。
    activities: activity 函数列表，或 {name: fn} 字典。
    task_queue/namespace/address: 显式值作为默认值，环境变量优先（与原各产品 worker 行为一致）。
    activity_workers: 非 None 时启用线程池执行同步 activity。
    passthrough_modules: 沙箱直通模块（领域模块导入期有副作用时填）。
    connect_retries: 连接失败重试次数（LifeTrip 用 30）。
    on_connect: 连接成功后、Worker 启动前的钩子（如 init_db）。
    """
    from temporalio.client import Client
    from temporalio.worker import Worker
    from temporalio.worker.workflow_sandbox import (
        SandboxedWorkflowRunner,
        SandboxRestrictions,
    )

    logging.basicConfig(level=logging.INFO)
    wfs = list(workflows) if isinstance(workflows, (list, tuple)) else [workflows]

    async def _connect(addr: str, ns: str) -> Client:
        last: Exception | None = None
        for attempt in range(max(1, connect_retries)):
            try:
                log.info("connecting Temporal | addr=%s ns=%s (attempt %d/%d)",
                         addr, ns, attempt + 1, max(1, connect_retries))
                return await Client.connect(addr, namespace=ns)
            except Exception as e:  # noqa: BLE001
                last = e
                if attempt + 1 >= max(1, connect_retries):
                    raise
                await asyncio.sleep(2)

    async def _main() -> None:
        # 环境变量优先；未设置时回退到显式默认值（与原 worker 的 os.getenv 默认值一致）
        tq = os.getenv(task_queue_env) or task_queue or "default-task-queue"
        ns = os.getenv(namespace_env) or namespace or "default"
        addr = os.getenv(address_env) or address or "127.0.0.1:7233"
        client = await _connect(addr, ns)
        if on_connect:
            on_connect()
        kwargs: dict[str, Any] = {
            "client": client,
            "task_queue": tq,
            "workflows": wfs,
            "activities": activities,
        }
        pts = set(passthrough_modules)
        if pts:
            kwargs["workflow_runner"] = SandboxedWorkflowRunner(
                restrictions=dataclasses.replace(
                    SandboxRestrictions.default,
                    passthrough_modules=SandboxRestrictions.default.passthrough_modules | pts,
                )
            )
        if activity_workers:
            with concurrent.futures.ThreadPoolExecutor(max_workers=activity_workers) as pool:
                kwargs["activity_executor"] = pool
                log.info("worker up | tq=%s ns=%s addr=%s", tq, ns, addr)
                await Worker(**kwargs).run()
        else:
            log.info("worker up | tq=%s ns=%s addr=%s", tq, ns, addr)
            await Worker(**kwargs).run()

    asyncio.run(_main())
