"""供应商连通性探测：用户自填 baseUrl 的最小 chat 调用。

从 main.py 下沉。安全约束不变：baseUrl 必须先过 net.guard 校验才允许出站
（SSRF），不跟随重定向，上游响应体不回显，错误只保留截断后的消息。
"""
from __future__ import annotations

import time

import httpx
from bizatlas.identity.crypto import PROVIDER_PRESETS
from bizatlas.net.guard import OutboundURLRejected, redact_detail, validate_outbound_url


def preset_base(provider: str) -> str:
    for pr in PROVIDER_PRESETS:
        if pr["provider"] == provider:
            return pr["baseUrl"]
    return ""


def preset_model(provider: str) -> str:
    for pr in PROVIDER_PRESETS:
        if pr["provider"] == provider:
            return pr["defaultModel"]
    return ""


def test_provider(api_key: str, base_url: str, model: str) -> dict:
    """直连供应商做一次最小 chat 调用，验证 key 可用。"""
    base = (base_url or "").rstrip("/")
    if not base:
        return {"ok": False, "latency_ms": 0, "error": "自定义供应商需填写 Base URL"}
    url = f"{base}/chat/completions"
    try:
        validate_outbound_url(url)
    except OutboundURLRejected as exc:
        return {"ok": False, "latency_ms": 0, "error": f"目标地址不允许访问：{exc}"}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model or "gpt-4o-mini",
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 4,
        "temperature": 0,
    }
    t0 = time.time()
    try:
        with httpx.Client(timeout=20.0, follow_redirects=False) as cli:
            r = cli.post(url, headers=headers, json=payload)
        latency = int((time.time() - t0) * 1000)
        if r.status_code == 200:
            return {"ok": True, "latency_ms": latency, "model": model or "gpt-4o-mini"}
        if r.is_redirect:
            return {
                "ok": False,
                "latency_ms": latency,
                "error": f"HTTP {r.status_code}: 供应商返回重定向，已拒绝跟随",
            }
        detail = ""
        try:
            detail = str((r.json() or {}).get("error", {}).get("message", ""))
        except Exception:  # noqa: BLE001
            detail = ""
        return {
            "ok": False,
            "latency_ms": latency,
            "error": f"HTTP {r.status_code}: {redact_detail(detail)}"
            if detail
            else f"HTTP {r.status_code}",
        }
    except Exception as exc:  # noqa: BLE001
        latency = int((time.time() - t0) * 1000)
        return {"ok": False, "latency_ms": latency, "error": redact_detail(str(exc))}
