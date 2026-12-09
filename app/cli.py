"""Console entry points exposed as Poetry scripts (see ``[project.scripts]`` in pyproject.toml)."""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# .env uses SSL_CERT_FILE/SSL_KEY_FILE for Docker TLS cert mounting, whereas
# OpenSSL/Python ssl/httpx treat SSL_CERT_FILE as the CA bundle for all outbound
# HTTPS requests. Local uvicorn HTTPS uses LUMIGEN_SSL_CERT_FILE/LUMIGEN_SSL_KEY_FILE.
_DOCKER_TLS_ENV_KEYS = ("SSL_CERT_FILE", "SSL_KEY_FILE")


def sanitize_docker_tls_env(env_path: Path | None = None) -> None:
    """Remove Docker TLS server cert/key env vars so OpenSSL/httpx keep the system CA bundle.

    When ``SSL_KEY_FILE`` is set in the environment, ``SSL_CERT_FILE`` belongs to the
    server TLS keypair rather than an outbound CA bundle, so both are removed. If only
    ``SSL_CERT_FILE`` is set and matches the value in ``.env``, it is also removed. Empty
    values are cleared so ``ssl.get_default_verify_paths()`` falls back cleanly.
    """
    from dotenv import dotenv_values

    resolved_env_path = env_path if env_path is not None else PROJECT_ROOT / ".env"

    if os.environ.get("SSL_CERT_FILE") == "":
        os.environ.pop("SSL_CERT_FILE", None)
    if os.environ.get("SSL_KEY_FILE") == "":
        os.environ.pop("SSL_KEY_FILE", None)

    if os.environ.get("SSL_KEY_FILE"):
        os.environ.pop("SSL_KEY_FILE", None)
        os.environ.pop("SSL_CERT_FILE", None)
        return

    env_cert = os.environ.get("SSL_CERT_FILE")
    if env_cert and resolved_env_path.is_file():
        dotenv_map = dotenv_values(resolved_env_path)
        dotenv_cert = (dotenv_map.get("SSL_CERT_FILE") or "").strip()
        if dotenv_cert and env_cert.strip() == dotenv_cert:
            os.environ.pop("SSL_CERT_FILE", None)


def _load_dotenv_safe(env_path: Path) -> None:
    """Load *env_path* without letting Docker TLS cert paths override OpenSSL's CA bundle."""
    from dotenv import load_dotenv

    sanitize_docker_tls_env(env_path)
    preexisting = {key for key in _DOCKER_TLS_ENV_KEYS if key in os.environ}
    load_dotenv(env_path)
    for key in _DOCKER_TLS_ENV_KEYS:
        if key not in preexisting:
            os.environ.pop(key, None)


def start() -> None:
    """Start the Lumigen web server with uvicorn.

    Reads ``BACKEND_HOST``/``HOST``, ``BACKEND_PORT``/``PORT``, ``UVICORN_RELOAD``,
    ``LUMIGEN_SSL_CERT_FILE`` and ``LUMIGEN_SSL_KEY_FILE`` from the environment and .env file.
    """
    import uvicorn

    from app.config import get_settings

    # Ensure .env is loaded into environment without breaking outbound HTTPS verification.
    _load_dotenv_safe(PROJECT_ROOT / ".env")

    settings = get_settings()
    host = os.getenv("BACKEND_HOST") or os.getenv("HOST") or settings.server_host
    raw_port = os.getenv("BACKEND_PORT") or os.getenv("PORT")
    port = int(raw_port) if raw_port else settings.server_port
    reload_enabled = os.getenv("UVICORN_RELOAD", "1") in {"1", "true", "True"}
    ssl_certfile = os.getenv("LUMIGEN_SSL_CERT_FILE") or None
    ssl_keyfile = os.getenv("LUMIGEN_SSL_KEY_FILE") or None
    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        reload=reload_enabled,
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
    )


def migrate() -> None:
    """Apply all pending Alembic migrations (equivalent to ``alembic upgrade head``).

    Runs from the project root because ``alembic.ini`` uses a relative SQLite path.
    """
    from alembic.config import Config

    from alembic import command

    os.chdir(PROJECT_ROOT)
    command.upgrade(Config(str(PROJECT_ROOT / "alembic.ini")), "head")
