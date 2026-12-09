from __future__ import annotations

from pathlib import Path

import pytest

from app.cli import _load_dotenv_safe, sanitize_docker_tls_env


def test_load_dotenv_safe_strips_docker_ssl_cert_and_key_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_KEY_FILE", raising=False)
    monkeypatch.delenv("LUMIGEN_SSL_CERT_FILE", raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "SSL_CERT_FILE=/tmp/self-signed.crt\n"
        "SSL_KEY_FILE=/tmp/self-signed.key\n"
        "LUMIGEN_SSL_CERT_FILE=/tmp/local-uvicorn.crt\n",
        encoding="utf-8",
    )

    _load_dotenv_safe(env_file)

    import os

    assert "SSL_CERT_FILE" not in os.environ
    assert "SSL_KEY_FILE" not in os.environ
    assert os.environ.get("LUMIGEN_SSL_CERT_FILE") == "/tmp/local-uvicorn.crt"


def test_load_dotenv_safe_preserves_preexisting_ssl_cert_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt")
    monkeypatch.delenv("SSL_KEY_FILE", raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "SSL_CERT_FILE=/tmp/self-signed.crt\n"
        "SSL_KEY_FILE=/tmp/self-signed.key\n",
        encoding="utf-8",
    )

    _load_dotenv_safe(env_file)

    import os

    assert os.environ.get("SSL_CERT_FILE") == "/etc/ssl/certs/ca-certificates.crt"
    assert "SSL_KEY_FILE" not in os.environ


def test_sanitize_docker_tls_env_clears_preexisting_pair_and_preserves_ca_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    env_file = tmp_path / ".env"
    env_file.write_text(
        "SSL_CERT_FILE=/tmp/self-signed.crt\n"
        "SSL_KEY_FILE=/tmp/self-signed.key\n",
        encoding="utf-8",
    )

    # 1. Pre-existing server cert+key pair (e.g. inherited from parent reloader / docker-compose)
    monkeypatch.setenv("SSL_CERT_FILE", "/tmp/self-signed.crt")
    monkeypatch.setenv("SSL_KEY_FILE", "/tmp/self-signed.key")
    sanitize_docker_tls_env(env_file)
    assert "SSL_CERT_FILE" not in os.environ
    assert "SSL_KEY_FILE" not in os.environ

    # 2. Pre-existing SSL_CERT_FILE alone matching .env's SSL_CERT_FILE
    monkeypatch.setenv("SSL_CERT_FILE", "/tmp/self-signed.crt")
    monkeypatch.delenv("SSL_KEY_FILE", raising=False)
    sanitize_docker_tls_env(env_file)
    assert "SSL_CERT_FILE" not in os.environ

    # 3. Real CA bundle without SSL_KEY_FILE and distinct from .env is preserved
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt")
    monkeypatch.delenv("SSL_KEY_FILE", raising=False)
    sanitize_docker_tls_env(env_file)
    assert os.environ.get("SSL_CERT_FILE") == "/etc/ssl/certs/ca-certificates.crt"

    # 4. Empty strings are cleared
    monkeypatch.setenv("SSL_CERT_FILE", "")
    monkeypatch.setenv("SSL_KEY_FILE", "")
    sanitize_docker_tls_env(env_file)
    assert "SSL_CERT_FILE" not in os.environ
    assert "SSL_KEY_FILE" not in os.environ


def test_load_dotenv_safe_strips_preexisting_docker_tls_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    env_file = tmp_path / ".env"
    env_file.write_text(
        "SSL_CERT_FILE=/tmp/self-signed.crt\n"
        "SSL_KEY_FILE=/tmp/self-signed.key\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("SSL_CERT_FILE", "/tmp/self-signed.crt")
    monkeypatch.setenv("SSL_KEY_FILE", "/tmp/self-signed.key")
    _load_dotenv_safe(env_file)

    assert "SSL_CERT_FILE" not in os.environ
    assert "SSL_KEY_FILE" not in os.environ
