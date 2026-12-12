"""hermes_core.config — 共享环境加载小工具。"""
from __future__ import annotations

import os
from typing import Any


def load_env_file(path: str) -> dict[str, str]:
    """解析 KEY=VALUE 格式的环境文件（兼容 systemd EnvironmentFile），返回覆盖字典。"""
    out: dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                out[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        return out
    return out


def env(name: str, default: Any = None) -> Any:
    return os.getenv(name, default)
