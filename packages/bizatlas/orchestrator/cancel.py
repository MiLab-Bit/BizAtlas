"""研判任务的取消令牌。

背景：SSE 断连后此前只停止「转发与入队」，后台研判线程仍会把整条多 Agent
管线跑完（含逐 Agent 的 LLM 调用），白白占用配额与 CPU。

做法：把「是否已取消」变成一个可传入管线的谓词，在**阶段边界**检查。
限制说清楚：单个 Agent 内部的 LLM/HTTP 调用不可中断（一个请求要么等到响应
要么等超时），所以最坏情况是「当前这一步跑完再停」，而不是立刻停。
"""

from __future__ import annotations

from typing import Callable, Protocol


class Cancelled(RuntimeError):
    """任务在阶段边界被取消：调用方应停止后续阶段，不产出 done 事件。"""


class CancelToken(Protocol):
    def is_set(self) -> bool: ...


def raise_if_cancelled(token: "CancelToken | None") -> None:
    if token is not None and token.is_set():
        raise Cancelled("任务已取消")


def cancelled_fn(token: "CancelToken | None") -> Callable[[], bool]:
    """把可选令牌收敛成一个空安全的判定函数，便于在管线里传阅。"""
    if token is None:
        return lambda: False
    return token.is_set
