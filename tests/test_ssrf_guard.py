"""SSRF 防护：用户填写的 baseUrl 不得让服务端访问内网 / 本机 / 云元数据。"""
from __future__ import annotations

import pytest
from bizatlas.net.guard import (
    OutboundURLRejected,
    redact_detail,
    validate_outbound_url,
)


def _resolver(mapping: dict[str, list[str]]):
    def _resolve(host: str, port: int) -> list[str]:
        if host not in mapping:
            raise OSError(f"unknown host {host}")
        return mapping[host]

    return _resolve


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000",
        "http://localhost:8000/v1",
        "http://0.0.0.0",
        "http://10.1.2.3",
        "http://172.16.0.9/v1",
        "http://192.168.1.10",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1",
        "http://[::1]:8000",
        "http://[fd00::1]",
        "http://[fe80::1]",
        "http://[::ffff:127.0.0.1]",
    ],
)
def test_rejects_private_and_loopback_targets(url):
    with pytest.raises(OutboundURLRejected):
        validate_outbound_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/x",
        "gopher://127.0.0.1:6379/_INFO",
        "",
        "https://",
        "http://example.com:99999",
    ],
)
def test_rejects_bad_scheme_or_malformed(url):
    with pytest.raises(OutboundURLRejected):
        validate_outbound_url(url)


def test_accepts_public_host():
    resolve = _resolver({"api.example.com": ["93.184.216.34"]})
    assert (
        validate_outbound_url("https://api.example.com/v1", resolver=resolve)
        == "https://api.example.com/v1"
    )
    assert (
        validate_outbound_url("http://93.184.216.34:8080/v1", resolver=resolve)
        == "http://93.184.216.34:8080/v1"
    )


def test_rejects_hostname_resolving_to_internal_ip():
    """公网域名被解析到内网（DNS 指向 / 重绑定）同样拒绝。"""
    resolve = _resolver({"evil.example.com": ["93.184.216.34", "127.0.0.1"]})
    with pytest.raises(OutboundURLRejected) as exc:
        validate_outbound_url("https://evil.example.com/v1", resolver=resolve)
    assert "127.0.0.1" in str(exc.value)


def test_rejects_unresolvable_host():
    with pytest.raises(OutboundURLRejected):
        validate_outbound_url("https://no-such-host.example/v1", resolver=_resolver({}))


def test_test_provider_blocks_internal_without_request(monkeypatch):
    """被拦截的地址不得发起任何真实请求。"""
    import httpx

    import apps.api.app.provider_probe as probe

    def _boom(*args, **kwargs):  # pragma: no cover - 仅在回归时触发
        raise AssertionError("不应发起出站请求")

    monkeypatch.setattr(httpx.Client, "post", _boom)
    res = probe.test_provider("sk-x", "http://127.0.0.1:8000", "gpt-4o-mini")
    assert res["ok"] is False
    assert "不允许访问" in res["error"]


def test_test_provider_does_not_echo_body(monkeypatch):
    """上游返回非 200 时只回显截断后的错误消息，不回显响应体。"""
    import httpx

    import apps.api.app.provider_probe as probe

    class _Resp:
        status_code = 500
        is_redirect = False
        text = "INTERNAL-SECRET-BODY " * 50

        def json(self):
            return {"error": {"message": "invalid api key"}}

    class _Client:
        def __init__(self, *a, **kw):
            assert kw.get("follow_redirects") is False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, **kw):
            return _Resp()

    monkeypatch.setattr(httpx, "Client", _Client)
    res = probe.test_provider("sk-x", "https://93.184.216.34", "gpt-4o-mini")
    assert res["ok"] is False
    assert "invalid api key" in res["error"]
    assert "INTERNAL-SECRET-BODY" not in res["error"]


def test_redact_detail_truncates():
    assert redact_detail("a" * 500) == "a" * 120
    assert redact_detail("line1\nline2") == "line1 line2"


def test_allow_private_flag_opens_the_gate():
    """自托管场景显式开启后允许内网地址（默认关闭，且必须显式传参）。"""
    assert (
        validate_outbound_url("http://127.0.0.1:8000", allow_private=True)
        == "http://127.0.0.1:8000"
    )
    with pytest.raises(OutboundURLRejected):
        validate_outbound_url("http://127.0.0.1:8000", allow_private=False)
