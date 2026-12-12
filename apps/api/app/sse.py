"""SSE 行格式化（从 main.py 下沉）。"""
from __future__ import annotations

import json


def sse_line(event: dict) -> str:
    """把事件 dict 格式化为一行 SSE（data: <json>\\n\\n）。"""
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
