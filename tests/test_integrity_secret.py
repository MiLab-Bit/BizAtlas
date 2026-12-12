"""生产态缺签名密钥：拒签、拒验，绝不产出可被伪造的「防篡改」记录。

开发密钥 `DEV_SECRET` 写在仓库里，任何人拿到仓库就能重算签名。静默回落到它，
比没有签名更危险——校验方会得到「校验通过」的结论。
"""
from __future__ import annotations

import pytest
from bizatlas.config import Settings, get_settings, validate_security_settings
from bizatlas.contracts.integrity import (
    DEV_SECRET,
    IntegritySecretMissing,
    sign,
    verify,
)

PAYLOAD = {"company": "宏图建材", "score": 96.2}


@pytest.fixture
def prod_env(monkeypatch):
    """切到生产态势（鉴权开启），测试结束恢复演示态。"""
    monkeypatch.setenv("BIZATLAS_AUTH_DISABLED", "false")
    monkeypatch.setenv("BIZATLAS_AUTH_SECRET", "a" * 64)
    monkeypatch.delenv("BIZATLAS_INTEGRITY_SECRET", raising=False)
    get_settings.cache_clear()
    yield monkeypatch
    monkeypatch.setenv("BIZATLAS_AUTH_DISABLED", "true")
    monkeypatch.delenv("BIZATLAS_INTEGRITY_SECRET", raising=False)
    get_settings.cache_clear()


def test_sign_refuses_without_secret_in_prod(prod_env):
    with pytest.raises(IntegritySecretMissing):
        sign("r1", PAYLOAD)


def test_verify_refuses_without_secret_in_prod(prod_env):
    """校验端同样拒验：否则会拿开发密钥比对，历史伪造记录反被判为「通过」。"""
    forged = sign("r1", PAYLOAD, secret=DEV_SECRET)
    with pytest.raises(IntegritySecretMissing):
        verify(forged, PAYLOAD)


def test_sign_and_verify_with_configured_secret(prod_env):
    prod_env.setenv("BIZATLAS_INTEGRITY_SECRET", "b" * 64)
    get_settings.cache_clear()

    validate_security_settings(Settings(bizatlas_auth_disabled=False, bizatlas_auth_secret="a" * 64,
                                        bizatlas_integrity_secret="b" * 64))
    rec = sign("r1", PAYLOAD)
    assert verify(rec, PAYLOAD)
    assert not verify(rec, {**PAYLOAD, "score": 60.0})
    assert rec.signature != sign("r1", PAYLOAD, secret=DEV_SECRET).signature


def test_demo_mode_still_signs_with_dev_key(monkeypatch):
    """演示态允许开发密钥（离线脚本/本地跑通），但会告警。"""
    monkeypatch.setenv("BIZATLAS_AUTH_DISABLED", "true")
    monkeypatch.delenv("BIZATLAS_INTEGRITY_SECRET", raising=False)
    monkeypatch.setenv("BIZATLAS_ENV", "dev")  # sign() 在 BIZATLAS_ENV=test 下刻意不告警
    get_settings.cache_clear()
    try:
        with pytest.warns(UserWarning):
            rec = sign("r1", PAYLOAD)
        assert verify(rec, PAYLOAD)
    finally:
        get_settings.cache_clear()
