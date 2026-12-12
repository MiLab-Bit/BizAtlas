"""启动期安全自检：鉴权开着却没有密钥，必须拒绝启动而不是静默放行。"""
from __future__ import annotations

import pytest
from bizatlas.bootstrap import check_auth_posture
from bizatlas.config import (
    InsecureConfigError,
    Settings,
    get_settings,
    validate_security_settings,
)


def test_enabled_without_secret_is_fatal():
    with pytest.raises(InsecureConfigError):
        validate_security_settings(Settings(bizatlas_auth_disabled=False, bizatlas_auth_secret=""))


def test_short_secret_is_fatal():
    with pytest.raises(InsecureConfigError):
        validate_security_settings(Settings(bizatlas_auth_disabled=False, bizatlas_auth_secret="short"))


def test_strong_secret_passes():
    validate_security_settings(
        Settings(
            bizatlas_auth_disabled=False,
            bizatlas_auth_secret="x" * 64,
            bizatlas_integrity_secret="y" * 64,
        )
    )


def test_prod_without_integrity_secret_is_fatal():
    """报告签名密钥缺失：sign() 会回落到仓库里的开发密钥，防篡改等于没有。"""
    with pytest.raises(InsecureConfigError):
        validate_security_settings(
            Settings(
                bizatlas_auth_disabled=False,
                bizatlas_auth_secret="x" * 64,
                bizatlas_integrity_secret="",
            )
        )


def test_short_integrity_secret_is_fatal():
    with pytest.raises(InsecureConfigError):
        validate_security_settings(
            Settings(
                bizatlas_auth_disabled=False,
                bizatlas_auth_secret="x" * 64,
                bizatlas_integrity_secret="short",
            )
        )


def test_disabled_mode_is_allowed_explicitly():
    validate_security_settings(Settings(bizatlas_auth_disabled=True, bizatlas_auth_secret=""))


def test_bootstrap_posture_refuses_to_start(monkeypatch):
    monkeypatch.setenv("BIZATLAS_AUTH_DISABLED", "false")
    monkeypatch.setenv("BIZATLAS_AUTH_SECRET", "")
    get_settings.cache_clear()
    try:
        with pytest.raises(InsecureConfigError):
            check_auth_posture()
    finally:
        monkeypatch.setenv("BIZATLAS_AUTH_DISABLED", "true")
        get_settings.cache_clear()


def test_app_lifespan_refuses_to_start(monkeypatch):
    """端到端：错误配置下应用起不来，不会带病对外服务。"""
    from fastapi.testclient import TestClient

    from apps.api.app.main import app

    monkeypatch.setenv("BIZATLAS_AUTH_DISABLED", "false")
    monkeypatch.setenv("BIZATLAS_AUTH_SECRET", "")
    get_settings.cache_clear()
    try:
        with pytest.raises(InsecureConfigError):
            with TestClient(app):
                pass
    finally:
        monkeypatch.setenv("BIZATLAS_AUTH_DISABLED", "true")
        get_settings.cache_clear()
