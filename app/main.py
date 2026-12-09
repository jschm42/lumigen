from __future__ import annotations

import base64
import copy
import difflib
import hashlib
import hmac
import io
import json
import logging
import secrets
import uuid
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

# For Python < 3.12 compatibility
try:
    from datetime import UTC
except ImportError:
    UTC = UTC

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, TimestampSigner
from PIL import Image, ImageOps
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload
from starlette.middleware.sessions import SessionMiddleware
from starlette.routing import Route
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.api import api_router
from app.api.generation import generation_service as api_generation_service
from app.cli import sanitize_docker_tls_env
from app.config import get_settings
from app.db import crud
from app.db.engine import SessionLocal, get_session, init_db
from app.db.models import Asset, ChatSession, Generation, User
from app.mcp_server import MCP_PATH, McpEndpoint, build_mcp_server
from app.providers.base import ExpandSpec, ProviderError
from app.providers.fal_upscale_adapter import FalUpscaleService
from app.providers.registry import ProviderRegistry
from app.services.agentic_service import AgenticService
from app.services.auth_service import AuthService
from app.services.enhancement_service import EnhancementService
from app.services.expand_service import ExpandService, ExpandValidationError
from app.services.external_generation_service import ExternalGenerationService
from app.services.gallery_service import GalleryService
from app.services.generation_service import GenerationService
from app.services.import_export_service import (
    export_all,
    export_models,
    export_profiles,
    export_styles,
    export_styles_zip,
    import_models,
    import_profiles,
    import_styles,
    import_styles_zip,
    validate_import_payload,
)
from app.services.model_config_service import ModelConfigService
from app.services.sidecar_service import SidecarService
from app.services.storage_service import StorageService
from app.services.style_service import ensure_default_styles
from app.services.thumbnail_service import ThumbnailService
from app.services.upscale_service import UpscaleService
from app.services.user_service import UserService
from app.utils.jsonutil import dumps_json
from app.utils.paths import ensure_dir
from app.utils.slugify import slugify

logger = logging.getLogger(__name__)
sanitize_docker_tls_env()
settings = get_settings()

logging.basicConfig(
    level=settings.log_level.upper(),
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

MAX_INPUT_IMAGES = 5
MAX_CATEGORY_NAME_LENGTH = 30
MAX_PROFILE_NAME_LENGTH = 50
MAX_MODEL_CONFIG_NAME_LENGTH = 50
MAX_FAL_MODEL_IDENTIFIER_LENGTH = 160
MAX_STYLE_NAME_LENGTH = 30
MAX_STYLE_DESCRIPTION_LENGTH = 120
MAX_STYLE_PROMPT_LENGTH = 1000
MAX_STYLE_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_UPLOAD_BYTES = (
    settings.max_upload_size_mb * 1024 * 1024
    if settings.max_upload_size_mb is not None
    else None
)
SESSION_INPUT_IMAGE_UPLOAD_SUBDIR = Path("temp") / "session-inputs"
ADMIN_SECTIONS = {"models", "dimensions", "categories", "enhancement", "about"}
ADMIN_USER_SECTIONS = {"models", "dimensions", "categories", "enhancement", "apikeys", "upscaling", "styles", "users", "transfer", "about"}
ADMIN_ROLE = "admin"
USER_ROLE = "user"
APP_COPYRIGHT_TEXT = "(c) 2026 by Jean Schmitz"
EXPAND_SUPPORTED_PROVIDERS = {"openai"}
OPENROUTER_ALLOWED_ASPECT_RATIOS = {
    "1:1",
    "1:4",
    "1:8",
    "2:3",
    "3:2",
    "3:4",
    "4:1",
    "4:3",
    "4:5",
    "5:4",
    "8:1",
    "9:16",
    "16:9",
    "21:9",
}
OPENROUTER_ALLOWED_IMAGE_SIZES = {"0.5K", "1K", "2K", "4K"}
GOOGLE_ALLOWED_ASPECT_RATIOS = {
    "1:1",
    "1:4",
    "1:8",
    "2:3",
    "3:2",
    "3:4",
    "4:1",
    "4:3",
    "4:5",
    "5:4",
    "8:1",
    "9:16",
    "16:9",
    "21:9",
}
GOOGLE_ALLOWED_RESOLUTIONS = {"512", "1K", "2K", "4K"}
FAL_ALLOWED_ASPECT_RATIOS = {
    "auto",
    "21:9",
    "16:9",
    "3:2",
    "4:3",
    "5:4",
    "1:1",
    "4:5",
    "3:4",
    "2:3",
    "9:16",
    "4:1",
    "1:4",
    "8:1",
    "1:8",
}
FAL_ALLOWED_RESOLUTIONS = {"0.5K", "1K", "2K", "4K"}
FAL_IMAGE_SIZE_TO_ASPECT_RATIO = {
    "square_hd": "1:1",
    "square": "1:1",
    "portrait_4_3": "3:4",
    "portrait_16_9": "9:16",
    "landscape_4_3": "4:3",
    "landscape_16_9": "16:9",
}


def parse_proxy_trusted_hosts(raw: str) -> str | list[str]:
    value = (raw or "").strip()
    if not value:
        return "127.0.0.1"
    if value == "*":
        return "*"
    hosts = [item.strip() for item in value.split(",") if item.strip()]
    if not hosts:
        return "127.0.0.1"
    return hosts


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    ensure_dir(settings.data_dir)
    ensure_dir(settings.default_base_dir)
    ensure_dir(settings.data_dir / "styles")
    init_db()
    with SessionLocal() as session:
        crud.ensure_default_storage_template(
            session,
            base_dir=settings.default_base_dir,
            template=settings.default_storage_template,
        )
        ensure_default_styles(session)
    async with mcp_endpoint.lifespan():
        yield


app = FastAPI(title=settings.app_name, lifespan=lifespan)
if settings.proxy_headers_enabled:
    app.add_middleware(
        ProxyHeadersMiddleware,
        trusted_hosts=parse_proxy_trusted_hosts(settings.proxy_headers_trusted_hosts),
    )
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret_key,
    session_cookie=settings.session_cookie_name,
    max_age=settings.session_max_age_seconds,
    same_site="lax",
    https_only=settings.session_https_only,
)

template_dir = Path(__file__).resolve().parent / "web" / "templates"
static_dir = Path(__file__).resolve().parent / "web" / "static"
dist_dir = Path(__file__).resolve().parent / "web" / "dist"

if template_dir.exists():
    templates = Jinja2Templates(directory=str(template_dir))
    templates.env.globals["app_version"] = settings.app_version
    templates.env.filters["dict"] = dict

    def static_url(path: str) -> str:
        normalized = path.lstrip("/")
        base_url = str(app.url_path_for("static", path=normalized))
        file_path = static_dir / normalized
        try:
            version = int(file_path.stat().st_mtime)
        except OSError:
            return base_url
        separator = "&" if "?" in base_url else "?"
        return f"{base_url}{separator}v={version}"

    templates.env.globals["static_url"] = static_url
else:
    templates = None

if static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

if (dist_dir / "spa-assets").exists():
    app.mount("/spa-assets", StaticFiles(directory=str(dist_dir / "spa-assets")), name="spa-assets")


@app.get("/app-logo.svg", include_in_schema=False)
def app_logo_endpoint() -> FileResponse:
    """Serve app logo SVG directly."""
    if (dist_dir / "app-logo.svg").exists():
        return FileResponse(dist_dir / "app-logo.svg", media_type="image/svg+xml")
    if (static_dir / "app-logo.svg").exists():
        return FileResponse(static_dir / "app-logo.svg", media_type="image/svg+xml")
    raise HTTPException(status_code=404, detail="Logo not found")


@app.get("/favicon.ico", include_in_schema=False)
def favicon_endpoint() -> FileResponse:
    """Serve favicon."""
    if (static_dir / "favicon.ico").exists():
        return FileResponse(static_dir / "favicon.ico", media_type="image/x-icon")
    if (dist_dir / "app-logo.svg").exists():
        return FileResponse(dist_dir / "app-logo.svg", media_type="image/svg+xml")
    if (static_dir / "app-logo.svg").exists():
        return FileResponse(static_dir / "app-logo.svg", media_type="image/svg+xml")
    raise HTTPException(status_code=404, detail="Favicon not found")


app.include_router(api_router)

# MCP endpoint for external apps; authenticates with its own bearer token.
mcp_endpoint = McpEndpoint(build_mcp_server(ExternalGenerationService(api_generation_service)))
app.router.routes.append(Route(MCP_PATH, endpoint=mcp_endpoint))

storage_service = StorageService(max_slug_length=settings.max_slug_length)
thumbnail_service = ThumbnailService(storage_service, max_px=settings.thumb_max_px)
sidecar_service = SidecarService(storage_service)
model_config_service = ModelConfigService(settings)
enhancement_service = EnhancementService(settings, model_config_service)
agentic_service = AgenticService(settings, model_config_service, enhancement_service)
upscale_service = UpscaleService(settings)
fal_upscale_service = FalUpscaleService()
provider_registry = ProviderRegistry(settings)
generation_service = GenerationService(
    settings=settings,
    registry=provider_registry,
    storage_service=storage_service,
    thumbnail_service=thumbnail_service,
    sidecar_service=sidecar_service,
    model_config_service=model_config_service,
    upscale_service=upscale_service,
    fal_upscale_service=fal_upscale_service,
    agentic_service=agentic_service,
)
gallery_service = GalleryService(default_page_size=settings.default_page_size)
auth_service = AuthService()


def has_bootstrapped_users(session: Session) -> bool:
    return crud.count_admin_users(session, active_only=False) > 0


def get_session_user_id(request: Request) -> int | None:
    raw = request.session.get("user_id")
    if isinstance(raw, int):
        return raw
    return None


def get_current_user(request: Request, session: Session) -> User | None:
    user_id = get_session_user_id(request)
    if not user_id:
        return None
    user = crud.get_user(session, user_id)
    if not user or not user.is_active:
        return None
    if not UserService.session_matches_user(request.session, user):
        return None
    return user


def clear_auth_session(request: Request) -> None:
    request.session.pop("user_id", None)
    request.session.pop("user_role", None)
    request.session.pop("username", None)
    request.session.pop("session_version", None)


def start_auth_session(request: Request, user: User) -> None:
    UserService.start_session(request.session, user)


def ensure_csrf_token(request: Request) -> str:
    token = request.session.get("csrf_token")
    issued_at = request.session.get("csrf_issued_at")
    now = int(datetime.now(UTC).timestamp())
    if isinstance(token, str) and token and isinstance(issued_at, int):
        if now - issued_at <= settings.csrf_token_ttl_seconds:
            return token
    token = secrets.token_urlsafe(32)
    request.session["csrf_token"] = token
    request.session["csrf_issued_at"] = now
    return token


if templates is not None:
    templates.env.globals["ensure_csrf_token"] = ensure_csrf_token


def is_csrf_valid(request: Request, provided: str | None) -> bool:
    expected = request.session.get("csrf_token")
    if not isinstance(expected, str) or not expected:
        return False
    candidate = (provided or "").strip()
    if not candidate:
        return False
    return hmac.compare_digest(expected, candidate)


def current_user_is_admin(request: Request) -> bool:
    return str(request.session.get("user_role") or "").strip().lower() == ADMIN_ROLE


def read_session_cookie_payload(request: Request) -> dict[str, Any]:
    cookie_value = request.cookies.get(settings.session_cookie_name)
    if not cookie_value:
        return {}
    signer = TimestampSigner(str(settings.session_secret_key))
    try:
        unsigned = signer.unsign(
            cookie_value,
            max_age=settings.session_max_age_seconds,
        )
        decoded = base64.b64decode(unsigned)
        payload = json.loads(decoded)
        if isinstance(payload, dict):
            return payload
    except (BadSignature, SignatureExpired, ValueError, TypeError, json.JSONDecodeError):
        return {}
    return {}


def _session_cookie_age_seconds(raw_cookie: str) -> float | None:
    """Return the age of the session cookie's signing timestamp in seconds.

    Returns ``None`` if the timestamp cannot be extracted.
    """
    signer = TimestampSigner(str(settings.session_secret_key))
    try:
        _value, date_signed = signer.unsign(
            raw_cookie,
            return_timestamp=True,
        )
    except (BadSignature, ValueError, TypeError):
        return None
    return datetime.now(UTC).timestamp() - date_signed.timestamp()


def _maybe_roll_session_cookie(response: Response, raw_cookie: str | None) -> None:
    """Re-sign the session cookie with a fresh timestamp when it is getting stale.

    HTMX fragment requests bypass ``layout.html`` and therefore never call
    ``ensure_csrf_token`` — the only code path that normally touches (and thus
    re-signs) the session.  Without this roll the cookie's signing timestamp
    eventually exceeds ``session_max_age_seconds`` even though the user is
    actively using the app, causing intermittent auth failures on endpoints
    such as ``/assets/{id}/download``.

    The cookie is only refreshed when:

    * the inner middleware stack did **not** already add a ``Set-Cookie`` for
      the session cookie (avoiding clobbering CSRF rotations or logins), and
    * the current signing timestamp is older than the configured refresh
      interval (avoiding a ``Set-Cookie`` on every single request).
    """
    if not raw_cookie:
        return

    cookie_name = settings.session_cookie_name
    for header_value in response.headers.getlist("set-cookie"):
        if header_value.lower().startswith(f"{cookie_name}="):
            return

    age = _session_cookie_age_seconds(raw_cookie)
    refresh_interval = max(settings.session_max_age_seconds // 4, 3600)
    if age is None or age < refresh_interval:
        return

    signer = TimestampSigner(str(settings.session_secret_key))
    try:
        unsigned = signer.unsign(
            raw_cookie.encode("utf-8"),
            max_age=settings.session_max_age_seconds,
        )
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return

    fresh = signer.sign(unsigned).decode("utf-8")
    security_flags = "httponly; samesite=lax"
    if settings.session_https_only:
        security_flags += "; secure"
    max_age_clause = f"Max-Age={settings.session_max_age_seconds}; " if settings.session_max_age_seconds else ""
    response.headers.append(
        "set-cookie",
        f"{cookie_name}={fresh}; path=/; {max_age_clause}{security_flags}",
    )


def login_redirect(next_path: str = "/") -> RedirectResponse:
    params = {"next": next_path}
    return RedirectResponse(url=f"/login?{urlencode(params)}", status_code=303)


def validate_csrf_or_raise(request: Request, csrf_token: str) -> None:
    if not is_csrf_valid(request, csrf_token):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")


def require_admin_or_redirect(request: Request) -> RedirectResponse | None:
    if current_user_is_admin(request):
        return None
    return RedirectResponse(
        url="/?workspace_view=chat&conversation=new&error=Admin+access+required",
        status_code=303,
    )


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request", "").lower() == "true"


def is_embedded_request(request: Request, *, include_htmx: bool = False) -> bool:
    """Return whether the current request should be treated as embedded UI."""
    embedded_param = request.query_params.get("embedded") == "1"
    fetch_dest = (request.headers.get("sec-fetch-dest") or "").lower()
    iframe_request = fetch_dest == "iframe"
    if include_htmx and is_htmx(request):
        return True
    return embedded_param and iframe_request


def is_spa_request(request: Request) -> bool:
    """Return True if request is from a browser targeting the Vue SPA."""
    path = request.url.path
    if (
        path.startswith("/api/")
        or path.startswith("/assets/")
        or path.startswith("/jobs/")
        or path.startswith("/static/")
        or path.startswith("/spa-assets/")
    ):
        return False
    ua = (request.headers.get("user-agent") or "").lower()
    if "testclient" in ua:
        return False
    if is_htmx(request):
        return False
    if request.query_params.get("ui") == "jinja":
        return False
    if templates is None:
        return True
    return (dist_dir / "index.html").exists()


def spa_fallback_response() -> HTMLResponse:
    """Fallback response when the Vue SPA distribution has not been built yet and Jinja templates are absent."""
    html_content = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Lumigen - Frontend Not Built</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #0b0f19; color: #f8fafc; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }
    .card { max-width: 520px; padding: 2.5rem; background: #111827; border-radius: 1.25rem; border: 1px solid rgba(255,255,255,0.1); text-align: center; box-shadow: 0 20px 25px -5px rgba(0,0,0,0.5); }
    h2 { color: #38bdf8; margin-top: 0; }
    p { color: #94a3b8; font-size: 0.95rem; line-height: 1.5; }
    pre { background: #030712; padding: 1rem; border-radius: 0.75rem; text-align: left; font-size: 0.85rem; color: #38bdf8; border: 1px solid rgba(255,255,255,0.05); }
  </style>
</head>
<body>
  <div class="card">
    <h2>Lumigen Frontend Not Built</h2>
    <p>The compiled frontend files at <code>app/web/dist/index.html</code> were not found.</p>
    <p>Please build the frontend or rebuild the Docker image:</p>
    <pre># Rebuild Docker image:
docker compose build --no-cache

# Or build locally:
cd frontend && npm install && npm run build</pre>
  </div>
</body>
</html>"""
    return HTMLResponse(status_code=503, content=html_content)


def serve_spa_index() -> Response:
    """Serve index.html from dist_dir or return fallback page if not built."""
    index_file = dist_dir / "index.html"
    if index_file.exists():
        return FileResponse(
            index_file,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )
    return spa_fallback_response()


# SPA-only client routes without a dedicated FastAPI handler.
SPA_PUBLIC_PATHS = frozenset({"/onboarding", "/forgot-password", "/reset-password"})
SPA_PRIVATE_PATHS = frozenset({"/account"})


@app.middleware("http")
async def auth_guard_middleware(request: Request, call_next):
    path = request.url.path
    is_static = (
        path.startswith("/static")
        or path.startswith("/spa-assets")
        or path.startswith("/temp")
        or ("/styles/" in path and path.endswith("/image"))
        or path == "/favicon.ico"
        or path == "/app-logo.svg"
    )
    # /mcp checks its own bearer token instead of the browser session.
    if is_static or path == MCP_PATH:
        return await call_next(request)

    session_payload = read_session_cookie_payload(request)
    session_user_id = session_payload.get("user_id")

    with SessionLocal() as session:
        users_exist = has_bootstrapped_users(session)
        user = None
        if isinstance(session_user_id, int):
            candidate = crud.get_user(session, session_user_id)
            if (
                candidate
                and candidate.is_active
                and UserService.session_matches_user(session_payload, candidate)
            ):
                user = candidate

    public_paths = {
        "/login",
        "/onboarding",
        "/forgot-password",
        "/reset-password",
        "/api/auth/status",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/setup",
        "/api/auth/password/forgot",
        "/api/auth/password/validate-token",
        "/api/auth/password/reset",
    }
    is_get = request.method.upper() == "GET"
    if path in public_paths:
        if users_exist and user and is_get and path == "/login":
            if is_spa_request(request):
                return serve_spa_index()
            return RedirectResponse(url="/", status_code=303)
        if is_get and path in SPA_PUBLIC_PATHS:
            return serve_spa_index()
        return await call_next(request)

    if not users_exist:
        if is_spa_request(request):
            return serve_spa_index()
        return RedirectResponse(url="/login", status_code=303)

    if not user:
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Authentication required"}, status_code=401)
        if is_spa_request(request):
            return serve_spa_index()
        return login_redirect(path)

    if is_get and path in SPA_PRIVATE_PATHS:
        return serve_spa_index()

    raw_cookie = request.cookies.get(settings.session_cookie_name)
    response = await call_next(request)
    _maybe_roll_session_cookie(response, raw_cookie)
    return response


def parse_optional_int(value: str | None) -> int | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return int(stripped)


def list_expand_profiles(profiles: list[Any]) -> list[Any]:
    """Return profiles currently eligible for edge expansion."""
    return [
        profile
        for profile in profiles
        if str(getattr(profile, "provider", "") or "").strip().lower() in EXPAND_SUPPORTED_PROVIDERS
    ]


def build_expand_spec_from_form(
    *,
    top: str,
    right: str,
    bottom: str,
    left: str,
    fill: str,
    continuation_prompt: str,
    source_asset_id: str,
) -> ExpandSpec:
    """Return a validated expand spec parsed from submitted form fields."""
    source_id = parse_optional_int(source_asset_id)
    if source_id is None or source_id <= 0:
        raise ValueError("Select an image to expand first")

    try:
        spec = ExpandSpec(
            top=parse_optional_int(top) or 0,
            right=parse_optional_int(right) or 0,
            bottom=parse_optional_int(bottom) or 0,
            left=parse_optional_int(left) or 0,
            fill=(fill or "transparent").strip() or "transparent",
            continuation_prompt=(continuation_prompt or "").strip() or None,
            source_asset_id=source_id,
        )
    except ValueError as exc:
        raise ValueError("Expand values must be whole numbers") from exc

    if max(spec.top, spec.right, spec.bottom, spec.left) <= 0:
        raise ValueError("Add at least one edge extension value greater than 0")

    try:
        ExpandService.validate(spec)
    except ExpandValidationError as exc:
        raise ValueError(str(exc)) from exc
    return spec


def resolve_default_storage_template_id(session: Session) -> int:
    storage_templates = crud.list_storage_templates(session)
    if not storage_templates:
        raise ValueError("No storage templates are configured")
    default_template = next((item for item in storage_templates if item.name == "default"), None)
    return (default_template or storage_templates[0]).id


def validate_profile_upscale_model(value: str) -> str | None:
    """Validate and return a local upscale model name, or ``None`` if blank."""
    candidate = (value or "").strip()
    if not candidate:
        return None
    local_models = set(upscale_service.list_available_models())
    if not local_models:
        raise ValueError("No local upscale models available. Please place a model in UPSCALER_MODEL_DIR first.")
    if candidate not in local_models:
        raise ValueError("Selected upscaling model is not available locally")
    return candidate


def validate_profile_upscale_provider(value: str) -> str | None:
    """Validate and return an upscale provider name, or ``None`` if no upscaling."""
    candidate = (value or "").strip().lower()
    if not candidate or candidate == "__none__":
        return None
    if candidate not in {"local", "fal"}:
        raise ValueError(f"Unknown upscale provider: {candidate!r}")
    return candidate


def normalize_fal_model_identifier(value: str) -> str:
    """Return a normalized FAL model identifier string."""
    normalized = (value or "").strip()
    if not normalized:
        raise ValueError("FAL model identifier is required")
    if len(normalized) > MAX_FAL_MODEL_IDENTIFIER_LENGTH:
        raise ValueError(
            f"FAL model identifier must be at most {MAX_FAL_MODEL_IDENTIFIER_LENGTH} characters"
        )
    return normalized


def parse_fal_model_params_json(value: str) -> dict[str, Any]:
    """Parse FAL model parameters from JSON text into a dictionary."""
    raw = (value or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"FAL model params must be valid JSON: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("FAL model params JSON must be an object")
    return parsed


def parse_generic_params_json(value: str) -> dict[str, Any]:
    """Parse generic model parameters from JSON text into a dictionary."""
    raw = (value or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Extra params must be valid JSON: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Extra params JSON must be an object")
    return parsed


def parse_profile_upscale_choice(
    session: Session,
    value: str,
) -> tuple[str | None, str | None, int | None]:
    """Resolve a profile upscale selection into provider, model identifier, and FAL model ID."""
    choice = (value or "").strip()
    if not choice or choice == "__none__":
        return None, None, None
    if choice == "fal":
        return "fal", None, None
    if choice.startswith("local:"):
        local_model = validate_profile_upscale_model(choice.split(":", 1)[1])
        return "local", local_model, None
    if choice.startswith("falm:") or choice.startswith("topaz:"):
        fal_model_id = parse_optional_int(choice.split(":", 1)[1])
        if fal_model_id is None or fal_model_id <= 0:
            raise ValueError("Selected FAL model is invalid")
        fal_model = crud.get_topaz_upscale_model(session, fal_model_id)
        if not fal_model:
            raise ValueError("Selected FAL model is not available")
        return "fal", fal_model.model_identifier, fal_model.id
    raise ValueError("Unknown upscale option")


def apply_openrouter_image_config(
    *,
    params_json: dict[str, Any],
    provider: str,
    aspect_ratio: str,
    image_size: str,
    allow_clear: bool = True,
) -> dict[str, Any]:
    merged = copy.deepcopy(params_json or {})
    provider_value = (provider or "").strip().lower()
    image_config_raw = merged.get("image_config")
    image_config = (
        copy.deepcopy(image_config_raw) if isinstance(image_config_raw, dict) else {}
    )

    if provider_value != "openrouter":
        image_config.pop("aspect_ratio", None)
        image_config.pop("image_size", None)
        if image_config:
            merged["image_config"] = image_config
        else:
            merged.pop("image_config", None)
        return merged

    ratio_value = (aspect_ratio or "").strip()
    image_size_value = (image_size or "").strip().upper()

    if ratio_value and ratio_value not in OPENROUTER_ALLOWED_ASPECT_RATIOS:
        raise ValueError("Invalid OpenRouter aspect ratio selected")
    if image_size_value and image_size_value not in OPENROUTER_ALLOWED_IMAGE_SIZES:
        raise ValueError("Invalid OpenRouter image size selected")

    if ratio_value:
        image_config["aspect_ratio"] = ratio_value
    elif allow_clear:
        image_config.pop("aspect_ratio", None)

    if image_size_value:
        image_config["image_size"] = image_size_value
    elif allow_clear:
        image_config.pop("image_size", None)

    if image_config:
        merged["image_config"] = image_config
    else:
        merged.pop("image_config", None)
    return merged


def apply_fal_image_config(
    *,
    params_json: dict[str, Any],
    provider: str,
    fal_aspect_ratio: str,
    fal_resolution: str,
    allow_clear: bool = True,
) -> dict[str, Any]:
    """Return params merged with validated FAL ratio/resolution settings."""
    merged = copy.deepcopy(params_json or {})
    provider_value = (provider or "").strip().lower()

    if provider_value != "fal":
        merged.pop("fal_aspect_ratio", None)
        merged.pop("fal_resolution", None)
        return merged

    ratio_value = (fal_aspect_ratio or "").strip()
    resolution_value = (fal_resolution or "").strip().upper()

    if not ratio_value:
        legacy_size = str(merged.get("fal_image_size") or "").strip()
        ratio_value = FAL_IMAGE_SIZE_TO_ASPECT_RATIO.get(legacy_size, "")

    if ratio_value and ratio_value not in FAL_ALLOWED_ASPECT_RATIOS:
        raise ValueError("Invalid FAL aspect ratio selected")
    if resolution_value and resolution_value not in FAL_ALLOWED_RESOLUTIONS:
        raise ValueError("Invalid FAL resolution selected")

    if ratio_value:
        merged["fal_aspect_ratio"] = ratio_value
    elif allow_clear:
        merged.pop("fal_aspect_ratio", None)

    if resolution_value:
        merged["fal_resolution"] = resolution_value
    elif allow_clear:
        merged.pop("fal_resolution", None)

    # Remove legacy key after migrating to explicit ratio/resolution.
    merged.pop("fal_image_size", None)
    return merged


def apply_google_image_config(
    *,
    params_json: dict[str, Any],
    provider: str,
    google_aspect_ratio: str,
    google_resolution: str,
    allow_clear: bool = True,
) -> dict[str, Any]:
    """Return params merged with validated Google ratio/resolution settings."""
    merged = copy.deepcopy(params_json or {})
    provider_value = (provider or "").strip().lower()
    image_config_raw = merged.get("image_config")
    image_config = (
        copy.deepcopy(image_config_raw) if isinstance(image_config_raw, dict) else {}
    )

    if provider_value != "google":
        image_config.pop("aspect_ratio", None)
        image_config.pop("image_size", None)
        if image_config:
            merged["image_config"] = image_config
        else:
            merged.pop("image_config", None)
        return merged

    ratio_value = (google_aspect_ratio or "").strip()
    resolution_value = (google_resolution or "").strip().upper()
    if resolution_value == "0.5K":
        resolution_value = "512"

    if ratio_value and ratio_value not in GOOGLE_ALLOWED_ASPECT_RATIOS:
        raise ValueError("Invalid Google aspect ratio selected")
    if resolution_value and resolution_value not in GOOGLE_ALLOWED_RESOLUTIONS:
        raise ValueError("Invalid Google resolution selected")

    if ratio_value:
        image_config["aspect_ratio"] = ratio_value
    elif allow_clear:
        image_config.pop("aspect_ratio", None)

    if resolution_value:
        image_config["image_size"] = resolution_value
    elif allow_clear:
        image_config.pop("image_size", None)

    if image_config:
        merged["image_config"] = image_config
    else:
        merged.pop("image_config", None)
    return merged


def normalize_thumb_size(value: str | None) -> str:
    candidate = (value or "md").strip().lower()
    if candidate in {"sm", "md", "lg"}:
        return candidate
    return "md"


def normalize_min_rating(value: int | None) -> int | None:
    if value is None:
        return None
    if value < 0:
        return 0
    if value > 5:
        return 5
    return value


def normalize_time_preset(value: str | None) -> str:
    candidate = (value or "today").strip().lower()
    aliases = {
        "this_week": "last_7_days",
        "this_month": "last_30_days",
    }
    candidate = aliases.get(candidate, candidate)
    if candidate in {
        "today",
        "last_7_days",
        "last_30_days",
        "last_60_days",
        "last_120_days",
        "last_year",
        "older",
        "custom",
    }:
        return candidate
    return "today"


def parse_optional_date(value: str | None) -> date | None:
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError("Invalid date format; use YYYY-MM-DD") from exc


def build_created_at_bounds(
    *,
    time_preset: str,
    from_date: date | None,
    to_date: date | None,
) -> tuple[datetime | None, datetime | None]:
    now = datetime.now()

    # Custom date range always wins over preset when at least one bound is provided.
    if from_date is not None or to_date is not None:
        start = (
            datetime.combine(from_date, datetime.min.time())
            if from_date is not None
            else None
        )
        end = (
            datetime.combine(to_date, datetime.max.time())
            if to_date is not None
            else None
        )
        return start, end

    if time_preset == "custom":
        return None, None
    if time_preset == "last_7_days":
        return now - timedelta(days=7), now
    if time_preset == "last_30_days":
        return now - timedelta(days=30), now
    if time_preset == "last_60_days":
        return now - timedelta(days=60), now
    if time_preset == "last_120_days":
        return now - timedelta(days=120), now
    if time_preset == "last_year":
        return now - timedelta(days=365), now
    if time_preset == "older":
        return None, now - timedelta(days=365)

    return now - timedelta(days=1), now


def generation_session_token(generation: Generation) -> str:
    snapshot = generation.request_snapshot_json or {}
    raw_token = snapshot.get("chat_session_id")
    if isinstance(raw_token, str):
        token = raw_token.strip()
        if token:
            return token
    if generation.profile_id is not None:
        return f"profile:{generation.profile_id}"
    return f"profile-name:{slugify(generation.profile_name, max_length=64, fallback='unknown')}"


def build_chat_session_token() -> str:
    return f"session:{uuid.uuid4().hex[:12]}"


def format_session_timestamp(value: datetime | None) -> str:
    if not value or value == datetime.min:
        return ""
    return value.strftime("%d.%m.%Y %H:%M")


def format_session_age(created_at: datetime | None) -> str:
    """Format the age of a session as Xh, Xd, Xw, or Xm."""
    if not created_at or created_at == datetime.min:
        return ""

    now = datetime.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_start = today_start - timedelta(days=1)
    delta = now - created_at

    total_seconds = int(delta.total_seconds())
    if total_seconds < 0:
        total_seconds = 0

    hours = total_seconds // 3600
    days = total_seconds // 86400
    weeks = days // 7
    months = days // 30

    # Today: show hours (>= 1 hour)
    if created_at >= today_start:
        if hours >= 1:
            return f"{hours}h"
        else:
            return "0h"
    # Yesterday: show hours or 1d
    elif created_at >= yesterday_start:
        if hours >= 1:
            return f"{hours}h"
        else:
            return "1d"
    # Less than 7 days
    elif days < 7:
        return f"{days}d"
    # Less than 30 days
    elif weeks < 4:
        return f"{weeks}w"
    # Older
    else:
        return f"{months}m"


def get_session_time_category(created_at: datetime | None) -> str:
    """Categorize a session by recency for grouped rendering in the sidebar."""
    if not created_at or created_at == datetime.min:
        return "older"

    now = datetime.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    seven_days_ago = today_start - timedelta(days=7)
    thirty_days_ago = today_start - timedelta(days=30)
    sixty_days_ago = today_start - timedelta(days=60)
    onehundredtwenty_days_ago = today_start - timedelta(days=120)
    one_year_ago = today_start - timedelta(days=365)

    if created_at >= today_start:
        return "today"
    if created_at >= seven_days_ago:
        return "last7days"
    if created_at >= thirty_days_ago:
        return "last30days"
    if created_at >= sixty_days_ago:
        return "last60days"
    if created_at >= onehundredtwenty_days_ago:
        return "last120days"
    if created_at >= one_year_ago:
        return "lastyear"
    return "older"


def get_session_time_category_label(value: str) -> str:
    labels = {
        "today": "Today",
        "last7days": "Last 7 days",
        "last30days": "Last 30 days",
        "last60days": "Last 60 days",
        "last120days": "Last 120 days",
        "lastyear": "Last year",
        "older": "Older",
    }
    return labels.get(value, "Older")


SESSION_MAX_DAYS: int | None = None
SESSION_PAGE_SIZE = 10
ARTBOOK_FILTER_MODES = {"all", "week", "today"}


def normalize_artbook_filter(value: str | None) -> str:
    """Return a supported Artbook filter mode."""
    mode = (value or "all").strip().lower()
    if mode in ARTBOOK_FILTER_MODES:
        return mode
    return "all"


def normalize_artbook_name_query(value: str | None) -> str:
    """Return a normalized name-like search query for Artbooks."""
    return str(value or "").strip()


def generation_session_cover_asset_id(generation: Generation) -> int | None:
    """Return the custom Artbook cover asset ID from a generation snapshot."""
    snapshot = generation.request_snapshot_json or {}
    raw_value = snapshot.get("chat_cover_asset_id")
    if isinstance(raw_value, int) and raw_value > 0:
        return raw_value
    if isinstance(raw_value, str):
        token = raw_value.strip()
        if token.isdigit():
            parsed = int(token)
            if parsed > 0:
                return parsed
    return None


def artbook_filter_label(value: str) -> str:
    """Return a human-readable label for the active Artbook filter."""
    labels = {
        "all": "All artbooks",
        "week": "Updated this week",
        "today": "Updated today",
    }
    return labels.get(value, "All artbooks")


def default_artbook_title(created_at: datetime | None) -> str:
    """Return the default title for an empty Artbook based on its creation date."""
    if not created_at or created_at == datetime.min:
        return "Artbook"
    return f"Artbook [{created_at.strftime('%d.%m.%Y')}]"


def resolve_artbook_title_for_token(session: Session, session_token: str) -> str:
    """Resolve a stable title for an Artbook token.

    Prefers the title persisted on the ``ChatSession`` row (set by the rename
    flow), then any explicit title stored in a generation's snapshot, and
    finally falls back to a date-based default title.
    """
    token = (session_token or "").strip()
    if not token or token == "new":
        return "Artbook"

    chat_session = crud.get_chat_session(session, token)
    if chat_session and isinstance(chat_session.title, str) and chat_session.title.strip():
        return chat_session.title.strip()

    generations = list_generations_for_session_token(session, token)
    for generation in reversed(generations):
        existing_title = generation_session_title(generation)
        if existing_title:
            return existing_title

    if chat_session:
        return default_artbook_title(chat_session.created_at)
    return default_artbook_title(datetime.now())


def build_session_items(
    session: Session,
    offset: int = 0,
    limit: int = SESSION_PAGE_SIZE,
    max_days: int | None = SESSION_MAX_DAYS,
    artbook_filter: str = "all",
    artbook_name_query: str = "",
) -> tuple[list[dict[str, Any]], bool]:
    """
    Build session items with pagination and time categorization.
    Returns (session_items, has_more).
    """
    query = select(Generation).options(selectinload(Generation.assets))
    if max_days is not None:
        now = datetime.now(UTC)
        cutoff_date = now - timedelta(days=max_days)
        query = query.where(Generation.created_at >= cutoff_date)
    query = query.order_by(Generation.created_at.desc(), Generation.id.desc())

    # First, get all generations to build session index
    all_generations = list(session.scalars(query).all())
    hidden_tokens: set[str] = set()
    for generation in all_generations:
        token = generation_session_token(generation)
        if generation_chat_hidden(generation) or generation_session_archived(generation):
            hidden_tokens.add(token)

    # Preload ChatSession rows so we can backfill custom titles for empty
    # artbooks (rename on an artbook with no generations yet) and for sessions
    # whose generations pre-date the title being moved onto ChatSession.
    chat_session_by_token: dict[str, ChatSession] = {
        str(row.chat_session_id or "").strip(): row
        for row in session.scalars(select(ChatSession)).all()
        if str(row.chat_session_id or "").strip()
    }

    # Build session index
    session_index: dict[str, dict[str, Any]] = {}
    for generation in all_generations:
        token = generation_session_token(generation)
        if token in hidden_tokens:
            continue
        if generation_chat_deleted(generation):
            continue
        custom_title = generation_session_title(generation)
        created_at = generation.created_at or datetime.min
        item = session_index.get(token)
        if not item:
            item = {
                "token": token,
                "profile_label": generation.profile_name or f"Session #{generation.id}",
                "custom_title": custom_title,
                "latest_generation_id": generation.id,
                "started_at": created_at,
                "latest_created_at": created_at,
                "latest_status": generation.status,
                "asset_ids": set(),
                "default_cover_asset_id": None,
                "custom_cover_asset_id": None,
            }
            session_index[token] = item
        if created_at >= item["latest_created_at"]:
            item["latest_generation_id"] = generation.id
            item["latest_created_at"] = created_at
            item["latest_status"] = generation.status
            if custom_title:
                item["custom_title"] = custom_title
        generation_asset_ids = {
            int(asset.id)
            for asset in generation.assets
            if getattr(asset, "id", None) is not None
        }
        item["asset_ids"].update(generation_asset_ids)

    # Backfill custom titles from the ChatSession row when no generation in the
    # session has a stored title (e.g. the artbook was renamed before the first
    # generation, or the snapshot was lost).
    for token, item in session_index.items():
        if item.get("custom_title"):
            continue
        chat_session = chat_session_by_token.get(token)
        if chat_session is not None and isinstance(chat_session.title, str):
            trimmed = chat_session.title.strip()
            if trimmed:
                item["custom_title"] = trimmed

    # Include empty ChatSession rows (Artbooks without generations yet).
    all_chat_sessions = list(
        session.scalars(
            select(ChatSession).order_by(
                ChatSession.updated_at.desc(),
                ChatSession.id.desc(),
            )
        ).all()
    )
    for chat_session in all_chat_sessions:
        token = str(chat_session.chat_session_id or "").strip()
        if not token or token in hidden_tokens or token in session_index:
            continue
        created_at = chat_session.created_at or datetime.min
        latest_at = chat_session.updated_at or created_at
        if max_days is not None:
            now = datetime.now(UTC)
            cutoff_date = now - timedelta(days=max_days)
            if latest_at < cutoff_date:
                continue

        explicit_title = (
            chat_session.title.strip()
            if isinstance(chat_session.title, str) and chat_session.title.strip()
            else ""
        )

        session_index[token] = {
            "token": token,
            "profile_label": default_artbook_title(created_at),
            "custom_title": explicit_title,
            "latest_generation_id": 0,
            "started_at": created_at,
            "latest_created_at": latest_at,
            "latest_status": "",
            "asset_ids": set(),
            "default_cover_asset_id": None,
            "custom_cover_asset_id": None,
        }

    # Determine default and custom Artbook cover IDs.
    for generation in reversed(all_generations):
        token = generation_session_token(generation)
        if token in hidden_tokens:
            continue
        item = session_index.get(token)
        if not item:
            continue

        # First generated image becomes the default Artbook cover.
        if item.get("default_cover_asset_id") is None:
            generation_assets = sorted(
                generation.assets,
                key=lambda asset: (getattr(asset, "id", 0) or 0),
            )
            if generation_assets and getattr(generation_assets[0], "id", None) is not None:
                item["default_cover_asset_id"] = int(generation_assets[0].id)

        custom_cover_id = generation_session_cover_asset_id(generation)
        if custom_cover_id:
            item["custom_cover_asset_id"] = custom_cover_id

    normalized_filter = normalize_artbook_filter(artbook_filter)
    normalized_name_query = normalize_artbook_name_query(artbook_name_query).lower()

    # Build and filter unique sessions.
    all_sessions = list(session_index.values())
    if normalized_filter == "today":
        now = datetime.now()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        all_sessions = [
            item
            for item in all_sessions
            if (item.get("latest_created_at") or datetime.min) >= today_start
        ]
    elif normalized_filter == "week":
        now = datetime.now()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = today_start - timedelta(days=today_start.weekday())
        all_sessions = [
            item
            for item in all_sessions
            if (item.get("latest_created_at") or datetime.min) >= week_start
        ]

    if normalized_name_query:
        query_parts = [part for part in normalized_name_query.split() if part]
        if query_parts:
            filtered_sessions: list[dict[str, Any]] = []
            for item in all_sessions:
                label = str(item.get("custom_title") or item.get("profile_label") or "Session").lower()
                if all(part in label for part in query_parts):
                    filtered_sessions.append(item)
            all_sessions = filtered_sessions

    all_sessions = sorted(
        all_sessions,
        key=lambda item: (
            item.get("latest_created_at") or datetime.min,
            item.get("latest_generation_id") or 0,
        ),
        reverse=True,
    )

    # Check if there are more sessions beyond the requested range
    has_more = len(all_sessions) > offset + limit

    # Get the requested slice
    session_slice = all_sessions[offset:offset + limit]

    # Build session items with time categories
    session_items = []
    for item in session_slice:
        started_at = item.get("started_at")
        latest_at = item.get("latest_created_at")
        started_label = format_session_timestamp(started_at)
        latest_label = format_session_timestamp(latest_at)
        base_label = str(item.get("profile_label") or "Session")
        custom_title = str(item.get("custom_title") or "").strip()
        available_asset_ids = set(item.get("asset_ids") or set())
        custom_cover_asset_id = item.get("custom_cover_asset_id")
        default_cover_asset_id = item.get("default_cover_asset_id")
        cover_asset_id: int | None = None
        if (
            isinstance(custom_cover_asset_id, int)
            and custom_cover_asset_id > 0
            and custom_cover_asset_id in available_asset_ids
        ):
            cover_asset_id = custom_cover_asset_id
        elif (
            isinstance(default_cover_asset_id, int)
            and default_cover_asset_id > 0
            and default_cover_asset_id in available_asset_ids
        ):
            cover_asset_id = default_cover_asset_id

        session_items.append({
            "token": item["token"],
            "label": custom_title or base_label,
            "subtitle": latest_label or started_label,
            "age": format_session_age(latest_at),
            "time_category": get_session_time_category(latest_at),
            "time_category_label": get_session_time_category_label(get_session_time_category(latest_at)),
            "latest_created_at": latest_at,
            "cover_asset_id": cover_asset_id,
            "cover_thumb_url": f"/assets/{cover_asset_id}/thumb" if cover_asset_id else "",
            "active_filter_label": artbook_filter_label(normalized_filter),
        })

    return session_items, has_more


def generation_session_title(generation: Generation) -> str:
    snapshot = generation.request_snapshot_json or {}
    raw_title = snapshot.get("chat_session_title")
    if isinstance(raw_title, str):
        return raw_title.strip()
    return ""


def generation_chat_hidden(generation: Generation) -> bool:
    snapshot = generation.request_snapshot_json or {}
    return bool(snapshot.get("chat_hidden"))


def generation_session_archived(generation: Generation) -> bool:
    snapshot = generation.request_snapshot_json or {}
    return bool(snapshot.get("chat_archived"))


def generation_chat_deleted(generation: Generation) -> bool:
    snapshot = generation.request_snapshot_json or {}
    return bool(snapshot.get("chat_deleted"))


def list_generations_for_session_token(
    db: Session,
    session_token: str,
    *,
    with_assets: bool = False,
) -> list[Generation]:
    token = (session_token or "").strip()
    if not token or token == "new":
        return []
    query = select(Generation)
    if with_assets:
        query = query.options(selectinload(Generation.assets))
    candidates = list(
        db.scalars(
            query.order_by(Generation.created_at.asc(), Generation.id.asc())
        ).all()
    )
    return [item for item in candidates if generation_session_token(item) == token]


def generate_workspace_redirect(
    *,
    conversation: str,
    workspace_view: str = "chat",
    error: str | None = None,
    extra_params: dict[str, str | int | bool | None] | None = None,
) -> RedirectResponse:
    view = (workspace_view or "chat").strip().lower()
    if view not in {"chat", "profiles", "gallery", "admin"}:
        view = "chat"
    params: dict[str, str] = {"workspace_view": view, "conversation": conversation}
    if error:
        params["error"] = error
    if extra_params:
        for key, value in extra_params.items():
            if value is None:
                continue
            string_value = str(value)
            if string_value == "":
                continue
            params[key] = string_value
    return RedirectResponse(url=f"/?{urlencode(params)}", status_code=303)


def safe_gallery_return_to(value: str | None) -> str:
    candidate = (value or "/gallery").strip()
    if candidate.startswith("/gallery"):
        return candidate
    return "/gallery"


def gallery_redirect(
    return_to: str | None = "/gallery",
    *,
    message: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    target = safe_gallery_return_to(return_to)
    params: dict[str, str] = {}
    if message:
        params["message"] = message
    if error:
        params["error"] = error
    if params:
        sep = "&" if "?" in target else "?"
        target = f"{target}{sep}{urlencode(params)}"
    return RedirectResponse(url=target, status_code=303)


def normalize_category_ids(values: list[int]) -> list[int]:
    return sorted({value for value in values if value > 0})


def normalize_category_name(value: str) -> str:
    normalized = (value or "").strip()
    if not normalized:
        raise ValueError("Category name is required")
    if len(normalized) > MAX_CATEGORY_NAME_LENGTH:
        raise ValueError(
            f"Category name must be at most {MAX_CATEGORY_NAME_LENGTH} characters"
        )
    return normalized


def normalize_style_name(value: str) -> str:
    """Normalize and validate a style name."""
    normalized = (value or "").strip()
    if not normalized:
        raise ValueError("Style name is required")
    if len(normalized) > MAX_STYLE_NAME_LENGTH:
        raise ValueError(
            f"Style name must be at most {MAX_STYLE_NAME_LENGTH} characters"
        )
    return normalized


def normalize_style_description(value: str) -> str:
    """Normalize and validate a style description."""
    normalized = (value or "").strip()
    if not normalized:
        raise ValueError("Style description is required")
    if len(normalized) > MAX_STYLE_DESCRIPTION_LENGTH:
        raise ValueError(
            f"Style description must be at most {MAX_STYLE_DESCRIPTION_LENGTH} characters"
        )
    return normalized


def normalize_style_prompt(value: str) -> str:
    """Normalize and validate a style prompt."""
    normalized = (value or "").strip()
    if not normalized:
        raise ValueError("Style prompt is required")
    if len(normalized) > MAX_STYLE_PROMPT_LENGTH:
        raise ValueError(
            f"Style prompt must be at most {MAX_STYLE_PROMPT_LENGTH} characters"
        )
    return normalized


def normalize_profile_name(value: str) -> str:
    normalized = (value or "").strip()
    if not normalized:
        raise ValueError("Profile name is required")
    if len(normalized) > MAX_PROFILE_NAME_LENGTH:
        raise ValueError(
            f"Profile name must be at most {MAX_PROFILE_NAME_LENGTH} characters"
        )
    return normalized


def normalize_model_config_name(value: str) -> str:
    normalized = (value or "").strip()
    if not normalized:
        raise ValueError("Model name is required")
    if len(normalized) > MAX_MODEL_CONFIG_NAME_LENGTH:
        raise ValueError(
            f"Model name must be at most {MAX_MODEL_CONFIG_NAME_LENGTH} characters"
        )
    return normalized


def normalize_admin_section(value: str | None) -> str:
    candidate = (value or "models").strip().lower()
    if candidate in ADMIN_USER_SECTIONS:
        return candidate
    return "models"


def normalize_user_role(value: str) -> str:
    role = (value or "").strip().lower()
    if role in {ADMIN_ROLE, USER_ROLE}:
        return role
    raise ValueError("Invalid role")


def admin_redirect(
    section: str,
    *,
    message: str | None = None,
    error: str | None = None,
    extra_params: dict[str, str | int | bool | None] | None = None,
) -> RedirectResponse:
    params: dict[str, str] = {"section": normalize_admin_section(section)}
    if message:
        params["message"] = message
    if error:
        params["error"] = error
    if extra_params:
        for key, value in extra_params.items():
            if value is None:
                continue
            params[key] = str(value)
    return RedirectResponse(url=f"/admin?{urlencode(params)}", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    next_url: str | None = Query(default="/", alias="next"),
    error: str | None = Query(default=None),
    message: str | None = Query(default=None),
    session: Session = Depends(get_session),
) -> Any:
    if is_spa_request(request):
        return serve_spa_index()
    if templates is None:
        return spa_fallback_response()

    users_exist = has_bootstrapped_users(session)
    token = ensure_csrf_token(request)
    next_path = (next_url or "/").strip() or "/"
    if not next_path.startswith("/"):
        next_path = "/"

    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "request": request,
            "csrf_token": token,
            "users_exist": users_exist,
            "next": next_path,
            "error": error or "",
            "message": message or "",
            "hide_header": True,
        },
    )


@app.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(...),
    next_url: str = Form(default="/", alias="next"),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    users_exist = has_bootstrapped_users(session)
    username_value = (username or "").strip()
    next_path = (next_url or "/").strip() or "/"
    if not next_path.startswith("/"):
        next_path = "/"

    if not users_exist:
        if len(username_value) < 3:
            return RedirectResponse(
                url="/login?error=Username+must+be+at+least+3+characters",
                status_code=303,
            )
        try:
            password_hash = auth_service.hash_password(password)
            user = crud.create_user(
                session,
                username=username_value,
                password_hash=password_hash,
                role=ADMIN_ROLE,
                is_active=True,
            )
            start_auth_session(request, user)
            return RedirectResponse(url="/", status_code=303)
        except (ValueError, IntegrityError) as exc:
            return RedirectResponse(url=f"/login?error={str(exc)}", status_code=303)

    user = crud.get_user_by_username(session, username_value)
    if not user or not user.is_active or not auth_service.verify_password(password, user.password_hash):
        params = {"next": next_path, "error": "Invalid credentials"}
        return RedirectResponse(url=f"/login?{urlencode(params)}", status_code=303)

    start_auth_session(request, user)
    return RedirectResponse(url=next_path, status_code=303)


@app.get("/logout")
def logout(request: Request) -> RedirectResponse:
    clear_auth_session(request)
    return RedirectResponse(url="/login?message=Logged+out", status_code=303)


@app.get("/", response_class=HTMLResponse)
def generate_page(
    request: Request,
    error: str | None = Query(default=None),
    conversation: str | None = Query(default=None),
    workspace_view: str | None = Query(default="chat"),
    asset_id: int | None = Query(default=None),
    artbook_filter: str = Query(default="all"),
    artbook_name_query: str = Query(default=""),
    session_offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
) -> Any:
    if is_spa_request(request):
        return serve_spa_index()
    if templates is None:
        return spa_fallback_response()

    active_workspace_view = (workspace_view or "chat").strip().lower()
    if active_workspace_view not in {"chat", "profiles", "gallery", "admin"}:
        active_workspace_view = "chat"
    if active_workspace_view == "admin" and not current_user_is_admin(request):
        active_workspace_view = "chat"

    active_artbook_filter = normalize_artbook_filter(artbook_filter)
    active_artbook_name_query = normalize_artbook_name_query(artbook_name_query)

    # Build full session list once; we derive the rendered page slice from it.
    all_sessions, _ = build_session_items(
        session,
        offset=0,
        limit=100000,
        max_days=SESSION_MAX_DAYS,
        artbook_filter=active_artbook_filter,
        artbook_name_query=active_artbook_name_query,
    )
    all_session_tokens = {item["token"] for item in all_sessions}

    active_conversation = (conversation or "").strip()
    if active_conversation:
        if active_conversation != "new" and active_conversation not in all_session_tokens:
            active_conversation = ""
    if not active_conversation:
        active_conversation = "new"

    effective_session_offset = session_offset
    if active_conversation not in {"", "new"}:
        active_index = next(
            (idx for idx, item in enumerate(all_sessions) if item["token"] == active_conversation),
            -1,
        )
        if active_index >= 0:
            effective_session_offset = (active_index // SESSION_PAGE_SIZE) * SESSION_PAGE_SIZE

    session_items = all_sessions[
        effective_session_offset:effective_session_offset + SESSION_PAGE_SIZE
    ]
    session_has_more = len(all_sessions) > effective_session_offset + SESSION_PAGE_SIZE

    # Keep heavy DB queries chat-only so sidebar workspace switches stay responsive.
    profiles = []
    model_configs: list[Any] = []
    dimension_presets = []
    enhancement_ready = False
    upscale_ready = False
    upscale_models: list[str] = []
    fal_upscale_models: list[Any] = []
    fal_upscale_ready = False
    last_profile_id = None
    last_model_config_id = None
    last_thumb_size = "md"
    last_selected_style_ids = ""
    last_llm_model = None
    llm_models: list[dict[str, str]] = []
    conversation_generations = []
    styles: list[Any] = []
    active_conversation_title = ""

    if active_workspace_view == "chat":
        profiles = crud.list_profiles(session)
        model_configs = crud.list_model_configs(session)
        expand_profiles = list_expand_profiles(profiles)
        dimension_presets = crud.list_dimension_presets(session)
        styles = crud.list_styles(session)
        enhancement_ready = enhancement_service.is_ready()
        llm_models = enhancement_service.list_available_llm_models()
        upscale_ready = upscale_service.is_available()
        upscale_models = upscale_service.list_available_models()
        fal_upscale_models = crud.list_topaz_upscale_models(
            session, enabled_only=True
        )
        fal_upscale_ready = bool(model_config_service.get_default_api_key("fal"))

        if active_conversation != "new":
            chat_session_prefs = crud.get_chat_session(session, active_conversation)
            if chat_session_prefs:
                last_profile_id = chat_session_prefs.last_profile_id
                last_model_config_id = chat_session_prefs.last_model_config_id
                last_thumb_size = chat_session_prefs.last_thumb_size or "md"
                last_selected_style_ids = chat_session_prefs.selected_style_ids or ""
                last_llm_model = chat_session_prefs.last_llm_model or None
            active_conversation_title = resolve_artbook_title_for_token(session, active_conversation)

        if active_conversation == "new":
            conversation_generations = []
        else:
            conversation_generations = [
                generation
                for generation in list_generations_for_session_token(session, active_conversation)
                if not generation_chat_hidden(generation)
                and not generation_session_archived(generation)
                and not generation_chat_deleted(generation)
            ]

    return templates.TemplateResponse(
        request,
        "generate.html",
        {
            "request": request,
            "profiles": profiles,
            "model_configs": model_configs,
            "expand_profiles": expand_profiles if active_workspace_view == "chat" else [],
            "dimension_presets": dimension_presets,
            "conversation_generations": conversation_generations,
            "session_items": session_items,
            "session_has_more": session_has_more,
            "session_offset": effective_session_offset,
            "active_conversation": active_conversation,
            "active_conversation_title": active_conversation_title,
            "workspace_view": active_workspace_view,
            "workspace_gallery_asset_id": asset_id,
            "artbook_filter": active_artbook_filter,
            "artbook_name_query": active_artbook_name_query,
            "hide_footer": True,
            "hide_header": True,
            "enhancement_ready": enhancement_ready,
            "llm_models": llm_models,
            "last_llm_model": last_llm_model,
            "upscale_ready": upscale_ready,
            "upscale_models": upscale_models,
            "fal_upscale_models": fal_upscale_models,
            "topaz_upscale_models": fal_upscale_models,
            "fal_upscale_ready": fal_upscale_ready,
            "styles": styles,
            "error": error or "",
            "last_profile_id": last_profile_id,
            "last_model_config_id": last_model_config_id,
            "last_thumb_size": last_thumb_size,
            "last_selected_style_ids": last_selected_style_ids,
        },
    )


def _session_input_base_dir() -> Path:
    """Return the managed base directory for temporary session input images."""
    base_dir = (settings.data_dir / SESSION_INPUT_IMAGE_UPLOAD_SUBDIR).resolve()
    ensure_dir(base_dir)
    return base_dir


def _session_input_subdir(chat_session_id: str) -> Path:
    """Return a deterministic subdirectory path for one chat session's temp inputs."""
    session_hash = hashlib.sha1(chat_session_id.encode("utf-8")).hexdigest()[:20]
    return Path(session_hash)


def _sanitize_mime_type(value: str | None) -> str:
    """Return a normalized MIME type for image payload validation."""
    mime = str(value or "").strip().lower()
    return mime if mime.startswith("image/") else "image/webp"


def _guess_extension(filename: str | None, mime_type: str) -> str:
    """Guess a safe file extension from filename or MIME type."""
    suffix = Path(str(filename or "")).suffix.lower().lstrip(".")
    if suffix in {"png", "jpg", "jpeg", "webp", "gif", "svg"}:
        return "jpg" if suffix == "jpeg" else suffix
    if mime_type == "image/svg+xml":
        return "svg"
    if mime_type == "image/png":
        return "png"
    if mime_type == "image/jpeg":
        return "jpg"
    if mime_type == "image/gif":
        return "gif"
    return "webp"


def _parse_style_ids_csv(value: str | None) -> list[int]:
    """Parse a CSV string of style IDs into a de-duplicated positive-int list."""
    parsed: list[int] = []
    for raw in str(value or "").split(","):
        token = raw.strip()
        if not token or not token.isdigit():
            continue
        style_id = int(token)
        if style_id <= 0 or style_id in parsed:
            continue
        parsed.append(style_id)
    return parsed


def _session_input_item_payload(row) -> dict[str, Any]:
    """Build a normalized JSON payload for one persisted session input image."""
    if row.source_type == "asset" and row.asset_id:
        return {
            "id": row.id,
            "source_type": row.source_type,
            "asset_id": row.asset_id,
            "file_name": row.file_name,
            "mime_type": row.mime_type,
            "thumbnail_url": f"/assets/{row.asset_id}/thumb",
        }
    return {
        "id": row.id,
        "source_type": row.source_type,
        "asset_id": None,
        "file_name": row.file_name,
        "mime_type": row.mime_type,
        "thumbnail_url": f"/api/session-input-images/{row.id}/thumb",
    }


def _delete_temp_session_input_files(row) -> None:
    """Delete temporary uploaded files for a session input image row if present."""
    if row.source_type != "uploaded":
        return
    base_dir = _session_input_base_dir()
    for relative_path in [row.thumbnail_file_path, row.original_file_path]:
        if not relative_path:
            continue
        try:
            storage_service.delete_relative_file(base_dir, relative_path)
        except ValueError:
            continue


@app.get("/workspace/profiles", response_class=HTMLResponse)
def workspace_profiles_fragment(
    request: Request,
    create: bool = Query(default=False),
    edit_id: int | None = Query(default=None),
    error: str | None = Query(default=None),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    """Return the embedded profiles workspace fragment."""
    profiles = crud.list_profiles(session)
    model_configs = crud.list_model_configs(session)
    categories = crud.list_categories(session)
    open_edit_id: int | None = None
    if edit_id is not None and crud.get_profile(session, edit_id):
        open_edit_id = edit_id
    fal_key = model_config_service.get_default_api_key("fal")

    return templates.TemplateResponse(
        request,
        "profiles.html",
        {
            "request": request,
            "profiles": profiles,
            "model_configs": model_configs,
            "categories": categories,
            "upscale_ready": upscale_service.is_available(),
            "upscale_models": upscale_service.list_available_models(),
            "fal_upscale_models": crud.list_topaz_upscale_models(
                session, enabled_only=False
            ),
            "topaz_upscale_models": crud.list_topaz_upscale_models(
                session, enabled_only=False
            ),
            "fal_upscale_ready": bool(fal_key),
            "error": error,
            "open_create_dialog": create,
            "open_edit_id": open_edit_id,
            "layout_template": "fragments/base_fragment.html",
        },
    )


@app.get("/workspace/gallery", response_class=HTMLResponse)
def workspace_gallery_fragment(
    request: Request,
    page: int = Query(default=1, ge=1),
    asset_id: int | None = Query(default=None),
    profile_name: str | None = Query(default=None),
    provider: str | None = Query(default=None),
    q: str | None = Query(default=None),
    category_ids: list[int] = Query(default=[]),
    min_rating: str | None = Query(default=None),
    unrated: bool = Query(default=False),
    time_preset: str | None = Query(default="today"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    thumb_size: str | None = Query(default="md"),
    message: str | None = Query(default=None),
    error: str | None = Query(default=None),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    """Return the embedded gallery workspace fragment."""
    return gallery_page(
        request,
        page=page,
        profile_name=profile_name,
        provider=provider,
        q=q,
        asset_id=asset_id,
        category_ids=category_ids,
        min_rating=min_rating,
        unrated=unrated,
        time_preset=time_preset,
        date_from=date_from,
        date_to=date_to,
        thumb_size=thumb_size,
        message=message,
        error=error,
        session=session,
    )


@app.get("/workspace/admin", response_class=HTMLResponse)
def workspace_admin_fragment(
    request: Request,
    section: str | None = Query(default="models"),
    message: str | None = Query(default=None),
    error: str | None = Query(default=None),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    """Return the embedded admin workspace fragment for the active section."""
    return admin_page(
        request,
        section=section,
        message=message,
        error=error,
        session=session,
    )


@app.post("/generate", response_class=HTMLResponse)
def generate_submit(
    request: Request,
    background_tasks: BackgroundTasks,
    prompt_user: str = Form(...),
    profile_id: int = Form(...),
    model_config_id: str = Form(default=""),
    conversation: str = Form(default=""),
    width: str = Form(default=""),
    height: str = Form(default=""),
    n_images: str = Form(default=""),
    seed: str = Form(default=""),
    aspect_ratio: str = Form(default=""),
    image_size: str = Form(default=""),
    fal_aspect_ratio: str = Form(default=""),
    fal_resolution: str = Form(default=""),
    fal_image_size: str = Form(default=""),
    google_aspect_ratio: str = Form(default=""),
    google_resolution: str = Form(default=""),
    upscale_model: str = Form(default="__profile__"),
    upscale_provider_override: str = Form(default="__profile__"),
    input_images: list[UploadFile] = File(default=[]),
    input_image_asset_id: str = Form(default=""),
    generation_mode: str = Form(default="generate"),
    expand_source_asset_id: str = Form(default=""),
    expand_top: str = Form(default=""),
    expand_right: str = Form(default=""),
    expand_bottom: str = Form(default=""),
    expand_left: str = Form(default=""),
    expand_fill: str = Form(default="transparent"),
    continuation_prompt: str = Form(default=""),
    style_ids: str = Form(default=""),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    validate_csrf_or_raise(request, csrf_token)
    profile = crud.get_profile(session, profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    try:
        overrides: dict[str, Any] = {}
        conversation_value = (conversation or "").strip()
        if not conversation_value or conversation_value == "new":
            resolved_conversation = build_chat_session_token()
        else:
            resolved_conversation = conversation_value
        overrides["chat_session_id"] = resolved_conversation

        model_cfg = None
        parsed_model_cfg_id = parse_optional_int(model_config_id)
        if parsed_model_cfg_id is not None:
            model_cfg = crud.get_model_config(session, parsed_model_cfg_id)
        if not model_cfg and getattr(profile, "model_config_id", None):
            model_cfg = crud.get_model_config(session, profile.model_config_id)
        if not model_cfg:
            all_configs = crud.list_model_configs(session)
            if all_configs:
                model_cfg = all_configs[0]

        if model_cfg:
            overrides["model_config_id"] = model_cfg.id
            overrides["provider"] = model_cfg.provider
            overrides["model"] = model_cfg.model
        elif getattr(profile, "provider", None) and getattr(profile, "model", None):
            overrides["provider"] = profile.provider
            overrides["model"] = profile.model

        upsert_kwargs: dict[str, Any] = {
            "chat_session_id": resolved_conversation,
            "last_profile_id": profile_id,
            "selected_style_ids": style_ids,
        }
        if "model_config_id" in overrides:
            upsert_kwargs["last_model_config_id"] = overrides["model_config_id"]
        crud.upsert_chat_session_preferences(session, **upsert_kwargs)
        overrides["chat_session_title"] = resolve_artbook_title_for_token(
            session,
            resolved_conversation,
        )

        prompt_user_original = prompt_user

        # Parse and inject selected style prompts
        chat_session_prefs = crud.get_chat_session(session, resolved_conversation)
        parsed_style_ids = _parse_style_ids_csv(
            chat_session_prefs.selected_style_ids if chat_session_prefs else ""
        )
        if not parsed_style_ids:
            parsed_style_ids = _parse_style_ids_csv(style_ids)
        selected_styles: list[Any] = []
        style_prompt_parts: list[str] = []
        if parsed_style_ids:
            selected_styles = crud.get_styles_by_ids(session, parsed_style_ids)
            style_prompt_parts = [s.prompt for s in selected_styles if s.prompt.strip()]
            if style_prompt_parts:
                prompt_user = prompt_user.rstrip() + "\n" + "\n".join(style_prompt_parts)

        selected_style_ids_csv = ",".join(str(style.id) for style in selected_styles)
        crud.upsert_chat_session_preferences(
            session,
            chat_session_id=resolved_conversation,
            selected_style_ids=selected_style_ids_csv,
        )

        overrides["prompt_user_original"] = prompt_user_original
        overrides["selected_style_ids"] = [style.id for style in selected_styles]
        overrides["selected_style_names"] = [style.name for style in selected_styles]

        generation_mode_value = (generation_mode or "generate").strip().lower()
        if generation_mode_value not in {"generate", "expand"}:
            raise ValueError("Unsupported generation mode")
        if generation_mode_value == "expand":
            provider_value = str(profile.provider or "").strip().lower()
            if provider_value not in EXPAND_SUPPORTED_PROVIDERS:
                raise ValueError("Edge expansion is currently only available for OpenAI profiles")
            expand_spec = build_expand_spec_from_form(
                top=expand_top,
                right=expand_right,
                bottom=expand_bottom,
                left=expand_left,
                fill=expand_fill,
                continuation_prompt=continuation_prompt,
                source_asset_id=expand_source_asset_id,
            )
            source_asset = crud.get_asset(session, int(expand_spec.source_asset_id or 0), with_generation=True)
            if not source_asset or not source_asset.generation:
                raise ValueError("Source image for edge expansion was not found")
            overrides["mode"] = "expand"
            overrides["expand"] = expand_spec
            if not prompt_user_original.strip() and expand_spec.continuation_prompt:
                prompt_user_original = expand_spec.continuation_prompt
                prompt_user = expand_spec.continuation_prompt
                overrides["prompt_user_original"] = prompt_user_original

        encoded_images: list[dict[str, str]] = []

        # Resolve DB-persisted session input images first.
        session_input_images = crud.list_session_input_images(session, resolved_conversation)
        for row in session_input_images:
            if row.source_type == "asset" and row.asset_id:
                asset = session.scalar(
                    select(Asset)
                    .options(selectinload(Asset.generation))
                    .where(Asset.id == row.asset_id)
                )
                if not asset or not asset.generation:
                    continue
                absolute_path = generation_service.asset_absolute_path(asset, which="file")
                if not absolute_path.exists():
                    continue
                with open(absolute_path, "rb") as f:
                    image_data = f.read()
                encoded_images.append(
                    {
                        "name": row.file_name or f"asset_{asset.id}",
                        "mime": row.mime_type or asset.mime,
                        "b64": base64.b64encode(image_data).decode("ascii"),
                    }
                )
                continue

            if row.source_type == "uploaded" and row.original_file_path:
                try:
                    absolute_path = storage_service.resolve_managed_path(
                        _session_input_base_dir(),
                        row.original_file_path,
                    )
                except ValueError:
                    continue
                if not absolute_path.exists():
                    continue
                with open(absolute_path, "rb") as f:
                    image_data = f.read()
                encoded_images.append(
                    {
                        "name": row.file_name or "input",
                        "mime": _sanitize_mime_type(row.mime_type),
                        "b64": base64.b64encode(image_data).decode("ascii"),
                    }
                )

        # Backward compatibility: handle legacy form param input_image_asset_id.
        asset_id_value = parse_optional_int(input_image_asset_id)
        if asset_id_value is not None:
            asset = session.scalar(
                select(Asset)
                .options(selectinload(Asset.generation))
                .where(Asset.id == asset_id_value)
            )
            if asset and asset.generation:
                absolute_path = generation_service.asset_absolute_path(asset, which="file")
                if absolute_path.exists():
                    with open(absolute_path, "rb") as f:
                        image_data = f.read()
                    encoded_images.append(
                        {
                            "name": f"asset_{asset.id}",
                            "mime": asset.mime,
                            "b64": base64.b64encode(image_data).decode("ascii"),
                        }
                    )

        # Backward compatibility: handle direct uploaded form input_images.
        if input_images:
            if len(input_images) + len(encoded_images) > MAX_INPUT_IMAGES:
                raise ValueError(f"Upload up to {MAX_INPUT_IMAGES} input images.")
            total_upload_bytes = 0
            for upload in input_images:
                content_type = (upload.content_type or "").lower()
                if not content_type.startswith("image/"):
                    raise ValueError("Input images must be valid image files.")
                data = upload.file.read()
                if not data:
                    continue
                total_upload_bytes += len(data)
                if MAX_UPLOAD_BYTES is not None and total_upload_bytes > MAX_UPLOAD_BYTES:
                    raise ValueError(
                        f"Upload exceeds the {settings.max_upload_size_mb} MB size limit."
                    )
                encoded_images.append(
                    {
                        "name": upload.filename or "input",
                        "mime": content_type,
                        "b64": base64.b64encode(data).decode("ascii"),
                    }
                )

        if encoded_images:
            overrides["input_images"] = encoded_images

        provider_value = str(profile.provider or "").strip().lower()
        if provider_value == "fal" and encoded_images:
            raise ValueError(
                "FAL provider does not support input images."
            )

        # Apply OpenRouter-specific, FAL-specific, Google-specific, or standard dimension overrides
        if provider_value == "openrouter":
            # For OpenRouter: process aspect_ratio and image_size
            params_json_copy = dict(profile.params_json or {})
            params_json_with_overrides = apply_openrouter_image_config(
                params_json=params_json_copy,
                provider=provider_value,
                aspect_ratio=aspect_ratio,
                image_size=image_size,
                allow_clear=False,
            )
            overrides["params_json"] = params_json_with_overrides
        elif provider_value == "fal":
            # For FAL: process explicit aspect ratio + resolution settings.
            params_json_copy = dict(profile.params_json or {})
            if (fal_image_size or "").strip() and not (fal_aspect_ratio or "").strip():
                # Backward-compatibility for older forms still submitting fal_image_size.
                params_json_copy["fal_image_size"] = (fal_image_size or "").strip()
            params_json_with_overrides = apply_fal_image_config(
                params_json=params_json_copy,
                provider=provider_value,
                fal_aspect_ratio=fal_aspect_ratio,
                fal_resolution=fal_resolution,
                allow_clear=False,
            )
            overrides["params_json"] = params_json_with_overrides
        elif provider_value == "google":
            # For Google: process explicit aspect ratio + resolution settings.
            params_json_copy = dict(profile.params_json or {})
            params_json_with_overrides = apply_google_image_config(
                params_json=params_json_copy,
                provider=provider_value,
                google_aspect_ratio=google_aspect_ratio,
                google_resolution=google_resolution,
                allow_clear=False,
            )
            overrides["params_json"] = params_json_with_overrides
        else:
            # For other providers: use width/height
            width_value = parse_optional_int(width)
            if width_value is not None:
                if width_value <= 0:
                    raise ValueError("Width must be greater than 0")
                overrides["width"] = width_value

            height_value = parse_optional_int(height)
            if height_value is not None:
                if height_value <= 0:
                    raise ValueError("Height must be greater than 0")
                overrides["height"] = height_value

        n_images_value = parse_optional_int(n_images)
        if n_images_value is not None:
            overrides["n_images"] = max(1, min(8, n_images_value))

        seed_value = parse_optional_int(seed)
        if seed_value is not None:
            overrides["seed"] = seed_value

        # Handle upscale provider/model overrides
        provider_choice = (upscale_provider_override or "__profile__").strip()
        upscale_choice = (upscale_model or "__profile__").strip()

        if provider_choice == "__none__" or upscale_choice == "__none__":
            # Explicit "no upscaling" override
            overrides["upscale_provider"] = None
            overrides["upscale_model"] = None
            overrides["upscale_topaz_model_id"] = None
        elif provider_choice == "__profile__" and upscale_choice == "__profile__":
            # Use profile settings — validate that the profile's upscale config is still valid
            profile_upscale_provider = str(profile.upscale_provider or "").strip().lower()
            profile_upscale_model = str(profile.upscale_model or "").strip()
            if profile_upscale_provider == "local" and profile_upscale_model:
                if not upscale_service.is_available():
                    raise ValueError("Local upscaler is not configured on this server")
                available = upscale_service.list_available_models()
                if available and profile_upscale_model not in available:
                    raise ValueError("Profile upscale model is not available")
            elif profile_upscale_provider == "fal":
                profile_fal_model_id = getattr(profile, "upscale_topaz_model_id", None)
                if profile_fal_model_id is not None:
                    fal_model = crud.get_topaz_upscale_model(session, int(profile_fal_model_id))
                    if not fal_model:
                        raise ValueError("Profile FAL model is not available")
        elif provider_choice == "fal" or (provider_choice == "__profile__" and upscale_choice == "fal"):
            # FAL.ai upscale override
            fal_key = model_config_service.get_default_api_key("fal")
            if not fal_key:
                raise ValueError("FAL.ai API key is not configured. Set it in Admin → Upscaling.")
            overrides["upscale_provider"] = "fal"
            overrides["upscale_model"] = None
            overrides["upscale_topaz_model_id"] = None
        elif upscale_choice.startswith("falm:") or upscale_choice.startswith("topaz:"):
            fal_key = model_config_service.get_default_api_key("fal")
            if not fal_key:
                raise ValueError("FAL.ai API key is not configured. Set it in Admin → Upscaling.")
            fal_model_id = parse_optional_int(upscale_choice.split(":", 1)[1])
            if fal_model_id is None or fal_model_id <= 0:
                raise ValueError("Selected FAL model is invalid")
            fal_model = crud.get_topaz_upscale_model(session, fal_model_id)
            if not fal_model or not fal_model.is_enabled:
                raise ValueError("Selected FAL model is not available")
            overrides["upscale_provider"] = "fal"
            overrides["upscale_model"] = fal_model.model_identifier
            overrides["upscale_topaz_model_id"] = fal_model.id
        elif upscale_choice.startswith("local:"):
            local_choice = upscale_choice.split(":", 1)[1]
            if not upscale_service.is_available():
                raise ValueError("Local upscaler is not configured on this server")
            available = upscale_service.list_available_models()
            if available and local_choice not in available:
                raise ValueError("Selected upscale model is not available")
            overrides["upscale_provider"] = "local"
            overrides["upscale_model"] = local_choice
            overrides["upscale_topaz_model_id"] = None
        elif upscale_choice and upscale_choice not in {"__profile__", "__none__"}:
            # Local model override
            if not upscale_service.is_available():
                raise ValueError("Local upscaler is not configured on this server")
            available = upscale_service.list_available_models()
            if available and upscale_choice not in available:
                raise ValueError("Selected upscale model is not available")
            overrides["upscale_provider"] = "local"
            overrides["upscale_model"] = upscale_choice
            overrides["upscale_topaz_model_id"] = None

        generation = generation_service.create_generation_from_profile(
            session,
            profile,
            prompt_user,
            overrides=overrides or None,
        )
        generation_service.enqueue(background_tasks, generation.id)
    except ValueError as exc:
        if is_htmx(request):
            return templates.TemplateResponse(
                request,
                "fragments/chat_error_item.html",
                {
                    "request": request,
                    "error_message": str(exc),
                },
            )
        params: dict[str, str] = {"error": str(exc)}
        conversation_value = (conversation or "").strip()
        if conversation_value and conversation_value not in {"new", "all"}:
            params["conversation"] = conversation_value
        return RedirectResponse(url=f"/?{urlencode(params)}", status_code=303)

    if is_htmx(request):
        conversation_value = (conversation or "").strip()
        if not conversation_value or conversation_value in {"new", "all"}:
            redirect_target = "/?" + urlencode(
                {
                    "conversation": resolved_conversation,
                    "workspace_view": "chat",
                }
            )
            response = HTMLResponse(content="")
            response.headers["HX-Redirect"] = redirect_target
            return response
        return templates.TemplateResponse(
            request,
            "fragments/chat_generation_item.html",
            {
                "request": request,
                "generation": generation,
                "assets": [],
            },
        )
    # Redirect to chat interface with the original session conversation
    return RedirectResponse(
        url=f"/?{urlencode({'workspace_view': 'chat', 'conversation': resolved_conversation})}",
        status_code=303,
    )

def _generate_text_diff(old_text: str, new_text: str) -> str:
    """Generate a simple HTML diff between two strings."""
    # Split into words to get a more granular diff than line-by-line
    old_words = old_text.split()
    new_words = new_text.split()

    matcher = difflib.SequenceMatcher(None, old_words, new_words)
    output = []

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            output.append(" ".join(old_words[i1:i2]))
        elif tag == 'insert':
            output.append(f'<span class="bg-green-100 dark:bg-green-900/30 text-green-800 dark:text-green-300 px-0.5 rounded">{" ".join(new_words[j1:j2])}</span>')
        elif tag == 'delete':
            output.append(f'<span class="bg-red-100 dark:bg-red-900/30 text-red-800 dark:text-red-300 px-0.5 rounded line-through">{" ".join(old_words[i1:i2])}</span>')
        elif tag == 'replace':
            output.append(f'<span class="bg-red-100 dark:bg-red-900/30 text-red-800 dark:text-red-300 px-0.5 rounded line-through">{" ".join(old_words[i1:i2])}</span>')
            output.append(f'<span class="bg-green-100 dark:bg-green-900/30 text-green-800 dark:text-green-300 px-0.5 rounded">{" ".join(new_words[j1:j2])}</span>')

    return " ".join(output)


@app.post("/api/enhance-prompt", response_class=HTMLResponse)
async def api_enhance_prompt(
    request: Request,
    prompt: str = Form(...),
    profile_id: str = Form(default=""),
    llm_model: str = Form(default=""),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    """Enhance the user prompt using the chosen LLM and return a preview fragment."""
    target_model = "Unknown"
    target_provider = "Unknown"
    model_specific_prompt = None

    if profile_id and profile_id not in {"null", "none", ""}:
        try:
            p_id = int(profile_id)
            profile = crud.get_profile(session, p_id)
            if profile:
                target_model = profile.model
                target_provider = profile.provider
                if profile.model_config:
                    model_specific_prompt = profile.model_config.enhancement_prompt
        except ValueError:
            pass

    try:
        result = await enhancement_service.enhance(
            prompt=prompt,
            model_specific_prompt=model_specific_prompt,
            target_model=target_model,
            target_provider=target_provider,
            llm_model=llm_model.strip() or None,
        )
        enhanced_prompt = result.get("enhanced_prompt", prompt)
        explanation = result.get("explanation", "Improved descriptive details.")

        diff_html = _generate_text_diff(prompt, enhanced_prompt)

        return templates.TemplateResponse(
            request,
            "fragments/enhancement_preview.html",
            {
                "request": request,
                "original_prompt": prompt,
                "enhanced_prompt": enhanced_prompt,
                "explanation": explanation,
                "diff_html": diff_html,
            },
        )
    except Exception as e:
        logger.error(f"Prompt enhancement failed: {e}")
        return HTMLResponse(
            content=f'<div class="p-4 bg-red-50 dark:bg-red-900/20 text-red-600 dark:text-red-400 rounded-lg border border-red-100 dark:border-red-900/30">Enhancement failed: {str(e)}</div>',
            status_code=200,
        )



@app.post("/sessions/rename")
def rename_chat_session(
    request: Request,
    session_token: str = Form(...),
    title: str = Form(...),
    active_conversation: str = Form(default=""),
    workspace_view: str = Form(default="chat"),
    artbook_filter: str = Form(default="all"),
    artbook_name_query: str = Form(default=""),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    token = (session_token or "").strip()
    if not token or token in {"all", "new"}:
        return generate_workspace_redirect(
            conversation=active_conversation or "new",
            workspace_view=workspace_view,
            error="Invalid session token",
            extra_params={
                "artbook_filter": normalize_artbook_filter(artbook_filter),
                "artbook_name_query": normalize_artbook_name_query(artbook_name_query),
            },
        )

    new_title = (title or "").strip()
    if not new_title:
        return generate_workspace_redirect(
            conversation=active_conversation or token,
            workspace_view=workspace_view,
            error="Session title must not be empty",
            extra_params={
                "artbook_filter": normalize_artbook_filter(artbook_filter),
                "artbook_name_query": normalize_artbook_name_query(artbook_name_query),
            },
        )

    generations = list_generations_for_session_token(session, token)
    chat_session_row = crud.get_chat_session(session, token)
    if not generations and not chat_session_row:
        return generate_workspace_redirect(
            conversation=active_conversation or "new",
            workspace_view=workspace_view,
            error="Session not found",
            extra_params={
                "artbook_filter": normalize_artbook_filter(artbook_filter),
                "artbook_name_query": normalize_artbook_name_query(artbook_name_query),
            },
        )

    # Persist the new title on the ChatSession row so empty Artbooks keep the
    # rename even before any generation exists. If the row is missing (legacy
    # data) but generations are present, lazily create it so the title sticks.
    if chat_session_row is None:
        chat_session_row = crud.upsert_chat_session_preferences(session, token)
    chat_session_row.title = new_title
    session.add(chat_session_row)

    for generation in generations:
        snapshot = dict(generation.request_snapshot_json or {})
        snapshot["chat_session_title"] = new_title
        generation.request_snapshot_json = snapshot
        session.add(generation)
    session.commit()

    target_conversation = (active_conversation or "").strip() or token
    return generate_workspace_redirect(
        conversation=target_conversation,
        workspace_view=workspace_view,
        extra_params={
            "artbook_filter": normalize_artbook_filter(artbook_filter),
            "artbook_name_query": normalize_artbook_name_query(artbook_name_query),
        },
    )


@app.post("/sessions/new")
def create_empty_artbook(
    request: Request,
    workspace_view: str = Form(default="chat"),
    artbook_filter: str = Form(default="all"),
    artbook_name_query: str = Form(default=""),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    """Create a new empty Artbook and navigate to its chat workspace."""
    validate_csrf_or_raise(request, csrf_token)

    token = ""
    for _ in range(10):
        candidate = build_chat_session_token()
        if not crud.get_chat_session(session, candidate):
            token = candidate
            break
    if not token:
        raise HTTPException(status_code=500, detail="Could not create a unique Artbook token")

    crud.upsert_chat_session_preferences(session, chat_session_id=token)

    return generate_workspace_redirect(
        conversation=token,
        workspace_view=workspace_view,
        extra_params={
            "artbook_filter": normalize_artbook_filter(artbook_filter),
            "artbook_name_query": normalize_artbook_name_query(artbook_name_query),
        },
    )


@app.post("/sessions/cover")
def set_chat_session_cover_image(
    request: Request,
    session_token: str = Form(...),
    asset_id: int = Form(...),
    active_conversation: str = Form(default=""),
    workspace_view: str = Form(default="chat"),
    artbook_filter: str = Form(default="all"),
    artbook_name_query: str = Form(default=""),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    """Set the selected asset as the Artbook cover image for a session."""
    validate_csrf_or_raise(request, csrf_token)
    token = (session_token or "").strip()
    normalized_filter = normalize_artbook_filter(artbook_filter)
    normalized_name_query = normalize_artbook_name_query(artbook_name_query)
    if not token or token in {"all", "new"}:
        return generate_workspace_redirect(
            conversation=active_conversation or "new",
            workspace_view=workspace_view,
            error="Invalid session token",
            extra_params={
                "artbook_filter": normalized_filter,
                "artbook_name_query": normalized_name_query,
            },
        )

    generations = list_generations_for_session_token(
        session,
        token,
        with_assets=True,
    )
    if not generations:
        return generate_workspace_redirect(
            conversation=active_conversation or "new",
            workspace_view=workspace_view,
            error="Session not found",
            extra_params={
                "artbook_filter": normalized_filter,
                "artbook_name_query": normalized_name_query,
            },
        )

    session_asset_ids = {
        int(asset.id)
        for generation in generations
        for asset in generation.assets
        if getattr(asset, "id", None) is not None
    }
    if asset_id not in session_asset_ids:
        return generate_workspace_redirect(
            conversation=active_conversation or token,
            workspace_view=workspace_view,
            error="Image does not belong to this session",
            extra_params={
                "artbook_filter": normalized_filter,
                "artbook_name_query": normalized_name_query,
            },
        )

    for generation in generations:
        snapshot = dict(generation.request_snapshot_json or {})
        snapshot["chat_cover_asset_id"] = int(asset_id)
        generation.request_snapshot_json = snapshot
        session.add(generation)
    session.commit()

    target_conversation = (active_conversation or "").strip() or token
    return generate_workspace_redirect(
        conversation=target_conversation,
        workspace_view=workspace_view,
        extra_params={
            "artbook_filter": normalized_filter,
            "artbook_name_query": normalized_name_query,
        },
    )


@app.post("/sessions/delete")
def delete_chat_session(
    request: Request,
    session_token: str = Form(...),
    active_conversation: str = Form(default=""),
    workspace_view: str = Form(default="chat"),
    artbook_filter: str = Form(default="all"),
    artbook_name_query: str = Form(default=""),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    token = (session_token or "").strip()
    if not token or token in {"all", "new"}:
        return generate_workspace_redirect(
            conversation=active_conversation or "new",
            workspace_view=workspace_view,
            error="Invalid session token",
            extra_params={
                "artbook_filter": normalize_artbook_filter(artbook_filter),
                "artbook_name_query": normalize_artbook_name_query(artbook_name_query),
            },
        )

    generations = list_generations_for_session_token(session, token)
    chat_session_row = crud.get_chat_session(session, token)
    if not generations and not chat_session_row:
        return generate_workspace_redirect(
            conversation=active_conversation or "new",
            workspace_view=workspace_view,
            error="Session not found",
            extra_params={
                "artbook_filter": normalize_artbook_filter(artbook_filter),
                "artbook_name_query": normalize_artbook_name_query(artbook_name_query),
            },
        )

    for generation in generations:
        snapshot = dict(generation.request_snapshot_json or {})
        snapshot["chat_hidden"] = True
        snapshot["chat_deleted"] = True
        snapshot.pop("chat_archived", None)
        snapshot.pop("chat_session_id", None)
        snapshot.pop("chat_session_title", None)
        generation.request_snapshot_json = snapshot
        session.add(generation)

    if chat_session_row is not None:
        session.delete(chat_session_row)
    session.commit()

    requested_active = (active_conversation or "").strip()
    next_conversation = "new" if requested_active == token else (requested_active or "new")
    return generate_workspace_redirect(
        conversation=next_conversation,
        workspace_view=workspace_view,
        extra_params={
            "artbook_filter": normalize_artbook_filter(artbook_filter),
            "artbook_name_query": normalize_artbook_name_query(artbook_name_query),
        },
    )


@app.post("/sessions/archive")
def archive_chat_session(
    request: Request,
    session_token: str = Form(...),
    active_conversation: str = Form(default=""),
    workspace_view: str = Form(default="chat"),
    artbook_filter: str = Form(default="all"),
    artbook_name_query: str = Form(default=""),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    token = (session_token or "").strip()
    if not token or token in {"all", "new"}:
        return generate_workspace_redirect(
            conversation=active_conversation or "new",
            workspace_view=workspace_view,
            error="Invalid session token",
            extra_params={
                "artbook_filter": normalize_artbook_filter(artbook_filter),
                "artbook_name_query": normalize_artbook_name_query(artbook_name_query),
            },
        )

    generations = list_generations_for_session_token(session, token)
    if not generations:
        return generate_workspace_redirect(
            conversation=active_conversation or "new",
            workspace_view=workspace_view,
            error="Session not found",
            extra_params={
                "artbook_filter": normalize_artbook_filter(artbook_filter),
                "artbook_name_query": normalize_artbook_name_query(artbook_name_query),
            },
        )

    for generation in generations:
        snapshot = dict(generation.request_snapshot_json or {})
        snapshot["chat_archived"] = True
        snapshot.pop("chat_deleted", None)
        generation.request_snapshot_json = snapshot
        session.add(generation)
    session.commit()

    requested_active = (active_conversation or "").strip()
    next_conversation = "new" if requested_active == token else (requested_active or "new")
    return generate_workspace_redirect(
        conversation=next_conversation,
        workspace_view=workspace_view,
        extra_params={
            "artbook_filter": normalize_artbook_filter(artbook_filter),
            "artbook_name_query": normalize_artbook_name_query(artbook_name_query),
        },
    )


def _build_session_markdown(
    session_title: str,
    token: str,
    generations: list[Generation],
    image_names: dict[int, list[str]],
) -> str:
    """Build a markdown summary for a session download archive.

    Args:
        session_title: Human-readable title for the session.
        token: The session token (used as fallback identifier).
        generations: Ordered list of Generation records for the session.
        image_names: Mapping of generation ID to list of image filenames in the ZIP.

    Returns:
        A UTF-8 markdown string describing the session.
    """
    lines: list[str] = []
    lines.append(f"# {session_title}\n")
    if generations:
        first_dt = generations[0].created_at
        last_dt = generations[-1].finished_at or generations[-1].created_at
        if first_dt:
            lines.append(f"**Started:** {first_dt.strftime('%Y-%m-%d %H:%M UTC')}\n")
        if last_dt and last_dt != first_dt:
            lines.append(f"**Last activity:** {last_dt.strftime('%Y-%m-%d %H:%M UTC')}\n")
    lines.append(f"**Session token:** `{token}`\n")
    lines.append(f"**Generations:** {len(generations)}\n")
    lines.append("\n---\n")

    for idx, gen in enumerate(generations, start=1):
        ts = gen.created_at.strftime("%Y-%m-%d %H:%M UTC") if gen.created_at else "unknown"
        lines.append(f"\n## Generation {idx} — {ts}\n")
        lines.append(f"**Prompt:** {gen.prompt_user or '_(none)_'}\n")
        if gen.prompt_final and gen.prompt_final != gen.prompt_user:
            lines.append(f"**Final prompt:** {gen.prompt_final}\n")
        lines.append(f"**Model:** {gen.model or '_(unknown)_'}\n")
        lines.append(f"**Provider:** {gen.provider or '_(unknown)_'}\n")
        lines.append(f"**Status:** {gen.status or '_(unknown)_'}\n")
        names = image_names.get(gen.id, [])
        if names:
            lines.append("\n**Images:**\n")
            for name in names:
                lines.append(f"- `{name}`\n")

    return "".join(lines)


@app.get("/sessions/download")
def download_session(
    request: Request,
    session_token: str = Query(...),
    session: Session = Depends(get_session),
) -> Response:
    """Download all images and a markdown summary for a session as a ZIP archive.

    Args:
        request: The incoming HTTP request.
        session_token: Token identifying the chat session to download.
        session: Database session dependency.

    Returns:
        A ZIP file response containing all session images and a markdown summary.
    """
    token = (session_token or "").strip()
    if not token or token in {"all", "new"}:
        raise HTTPException(status_code=400, detail="Invalid session token")

    generations = list(
        session.scalars(
            select(Generation)
            .options(selectinload(Generation.assets))
            .order_by(Generation.created_at.asc(), Generation.id.asc())
        ).all()
    )
    generations = [g for g in generations if generation_session_token(g) == token]

    if not generations:
        raise HTTPException(status_code=404, detail="Session not found")

    # Determine the session title for the archive filename and markdown.
    session_title = generation_session_title(generations[0]) if generations else ""
    if not session_title:
        session_title = str(generations[0].profile_name or "Session") if generations else "Session"
    slug = slugify(session_title, max_length=48, fallback="session")
    date_str = generations[0].created_at.strftime("%Y%m%d") if generations[0].created_at else "unknown"
    zip_filename = f"session-{slug}-{date_str}.zip"

    # Build the ZIP in memory.
    buf = io.BytesIO()
    image_names: dict[int, list[str]] = {}
    global_index = 1
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for gen in generations:
            gen_names: list[str] = []
            for asset in gen.assets:
                try:
                    abs_path = generation_service.asset_absolute_path(asset, which="file")
                except ValueError:
                    logging.getLogger(__name__).warning(
                        "Skipping asset %s for session download: path could not be resolved",
                        getattr(asset, "id", "?"),
                    )
                    continue
                if not abs_path.exists():
                    continue
                ext = Path(asset.file_path).suffix or ".png"
                arc_name = f"images/{global_index:03d}{ext}"
                zf.write(abs_path, arcname=arc_name)
                gen_names.append(arc_name)
                global_index += 1
            image_names[gen.id] = gen_names

        markdown_content = _build_session_markdown(session_title, token, generations, image_names)
        zf.writestr("session.md", markdown_content.encode("utf-8"))

    buf.seek(0)
    return Response(
        content=buf.read(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{zip_filename}"'},
    )


@app.get("/jobs/{generation_id}", response_class=HTMLResponse)
def job_status(
    request: Request,
    generation_id: int,
    view: str = Query(default="default"),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    generation = session.scalar(
        select(Generation)
        .options(selectinload(Generation.assets))
        .where(Generation.id == generation_id)
    )
    if not generation:
        raise HTTPException(status_code=404, detail="Job not found")

    assets = sorted(generation.assets, key=lambda item: item.id)
    template_name = (
        "fragments/chat_generation_item.html"
        if view.strip().lower() == "chat"
        else "fragments/job_status.html"
    )
    return templates.TemplateResponse(
        request,
        template_name,
        {
            "request": request,
            "generation": generation,
            "assets": assets,
        },
    )


@app.post("/jobs/{generation_id}/cancel", response_class=HTMLResponse)
def job_cancel(
    request: Request,
    generation_id: int,
    view: str = Query(default="default"),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    validate_csrf_or_raise(request, csrf_token)
    generation = generation_service.cancel_generation(session, generation_id)
    if not generation:
        raise HTTPException(status_code=404, detail="Job not found")

    assets = (
        sorted(generation.assets, key=lambda item: item.id) if generation.assets else []
    )
    if is_htmx(request):
        template_name = (
            "fragments/chat_generation_item.html"
            if view.strip().lower() == "chat"
            else "fragments/job_status.html"
        )
        return templates.TemplateResponse(
            request,
            template_name,
            {
                "request": request,
                "generation": generation,
                "assets": assets,
            },
        )
    return RedirectResponse(url=f"/jobs/{generation.id}", status_code=303)


@app.get("/api/providers/{provider}/models", response_class=JSONResponse)
async def provider_models(
    request: Request,
    provider: str,
    api_key: str | None = Query(default=None),
) -> JSONResponse:
    """Return the list of model IDs available from *provider*.

    The optional ``api_key`` query parameter lets the admin UI pass an inline
    key from the model-config dialog. When omitted, the registry falls back to
    the centrally stored or ``.env``-configured key for the provider.
    """
    # Resolve API key: inline takes priority, otherwise use centrally stored DB key
    inline_key = ((api_key or "").strip() or None)
    if not inline_key:
        inline_key = model_config_service.get_default_api_key(provider.strip())

    try:
        models = await provider_registry.list_models(
            provider.strip(),
            api_key=inline_key,
        )
        return JSONResponse(
            {"provider": provider, "models": models, "error": None}
        )
    except ProviderError as exc:
        return JSONResponse(
            {"provider": provider, "models": [], "error": str(exc)}
        )


@app.post("/api/providers/{provider}/test", response_class=JSONResponse)
async def provider_test(
    request: Request,
    provider: str,
) -> JSONResponse:
    """Run a tiny generation request to verify *provider* connectivity.

    Admin-only. The request body is JSON of the form ``{"model": "...",
    "api_key": "..."}``. ``api_key`` is optional — when omitted, the registry
    falls back to the centrally stored or ``.env``-configured key.
    """
    denied = require_admin_or_redirect(request)
    if denied:
        return JSONResponse(
            {"provider": provider, "error": "Admin access required.", "image": None},
            status_code=403,
        )

    provider_name = provider.strip()
    if provider_name not in provider_registry.provider_names():
        return JSONResponse(
            {"provider": provider_name, "error": "Unsupported provider.", "image": None},
            status_code=404,
        )

    try:
        payload = await request.json()
    except Exception:
        payload = {}

    model = str(payload.get("model") or "").strip()
    if not model:
        return JSONResponse(
            {
                "provider": provider_name,
                "error": "Model is required.",
                "image": None,
            },
            status_code=422,
        )

    inline_key_raw = payload.get("api_key")
    inline_key: str | None = None
    if isinstance(inline_key_raw, str):
        inline_key = inline_key_raw.strip() or None

    # If no inline key provided, try to get the centrally stored API key from DB
    if not inline_key:
        inline_key = model_config_service.get_default_api_key(provider_name)

    try:
        result = await provider_registry.test_connection(
            provider_name, model=model, api_key=inline_key
        )
    except ProviderError as exc:
        return JSONResponse(
            {"provider": provider_name, "error": str(exc), "image": None}
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {
                "provider": provider_name,
                "error": f"Test failed: {exc.__class__.__name__}: {exc}",
                "image": None,
            }
        )

    if not result.images:
        return JSONResponse(
            {
                "provider": provider_name,
                "error": "Provider returned no image data.",
                "image": None,
            }
        )

    image = result.images[0]
    data_url = (
        f"data:{image.mime};base64,"
        + base64.b64encode(image.data).decode("ascii")
    )
    return JSONResponse(
        {
            "provider": provider_name,
            "error": None,
            "image": {
                "data_url": data_url,
                "mime": image.mime,
                "width": image.width,
                "height": image.height,
                "model": model,
            },
        }
    )


@app.get("/admin", response_class=HTMLResponse)
def admin_page(
    request: Request,
    section: str | None = Query(default="models"),
    message: str | None = Query(default=None),
    error: str | None = Query(default=None),
    fal_model_create_open: str | None = Query(default=None),
    fal_model_edit_id: str | None = Query(default=None),
    fal_model_name: str | None = Query(default=None),
    fal_model_identifier: str | None = Query(default=None),
    fal_model_params_json: str | None = Query(default=None),
    fal_model_is_enabled: str | None = Query(default=None),
    session: Session = Depends(get_session),
) -> Any:
    denied = require_admin_or_redirect(request)
    if denied:
        return denied

    if is_spa_request(request):
        return serve_spa_index()
    if templates is None:
        return spa_fallback_response()

    encryption_ready = bool((settings.provider_config_key or "").strip())
    active_admin_section = normalize_admin_section(section)

    # Load only section-relevant data so unrelated admin sections do not require
    # every DB query (important for lightweight/fake sessions in tests).
    model_configs = (
        crud.list_model_configs(session)
        if active_admin_section in {"models", "styles"}
        else []
    )
    dimension_presets = (
        crud.list_dimension_presets(session)
        if active_admin_section == "dimensions"
        else []
    )
    categories = crud.list_categories(session) if active_admin_section == "categories" else []
    styles = crud.list_styles(session) if active_admin_section == "styles" else []
    users = crud.list_users(session) if active_admin_section == "users" else []
    enhancement_config = (
        crud.get_enhancement_config(session)
        if active_admin_section == "enhancement"
        else None
    )

    # Build per-provider API key info for the "API Keys" admin section
    provider_names = provider_registry.provider_names()
    provider_api_key_rows = {row.provider: row for row in crud.list_provider_api_keys(session)}
    provider_api_key_info = [
        {
            "provider": p,
            "has_db_key": p in provider_api_key_rows,
            "has_env_key": model_config_service.has_env_api_key(p),
        }
        for p in provider_names
        if p in model_config_service.PROVIDER_API_KEY_ATTR
    ]

    # Build upscaling info for the "Upscaling" admin section.
    upscaling_info = {
        "local_available": False,
        "local_models": [],
        "fal_has_db_key": False,
        "fal_has_env_key": bool(settings.fal_api_key),
        "fal_models": [],
        "topaz_models": [],
        "fal_model_create_open": False,
        "fal_model_edit_id": None,
        "fal_model_draft_name": fal_model_name or "",
        "fal_model_draft_identifier": fal_model_identifier or "",
        "fal_model_draft_params_json": fal_model_params_json if fal_model_params_json is not None else "{}",
        "fal_model_draft_enabled": False,
    }
    if active_admin_section == "upscaling":
        fal_api_key_row = provider_api_key_rows.get("fal")
        create_dialog_open = str(fal_model_create_open or "").strip().lower() in {
            "1",
            "true",
            "on",
            "yes",
        }
        try:
            edit_dialog_model_id = parse_optional_int(fal_model_edit_id)
        except ValueError:
            edit_dialog_model_id = None
        if edit_dialog_model_id is not None and edit_dialog_model_id <= 0:
            edit_dialog_model_id = None
        draft_enabled = str(fal_model_is_enabled or "").strip().lower() in {
            "1",
            "true",
            "on",
            "yes",
        }
        upscaling_info = {
            "local_available": upscale_service.is_available(),
            "local_models": upscale_service.list_available_models(),
            "fal_has_db_key": fal_api_key_row is not None,
            "fal_has_env_key": bool(settings.fal_api_key),
            "fal_models": crud.list_topaz_upscale_models(session, enabled_only=False),
            "topaz_models": crud.list_topaz_upscale_models(session, enabled_only=False),
            "fal_model_create_open": create_dialog_open,
            "fal_model_edit_id": edit_dialog_model_id,
            "fal_model_draft_name": fal_model_name or "",
            "fal_model_draft_identifier": fal_model_identifier or "",
            "fal_model_draft_params_json": fal_model_params_json if fal_model_params_json is not None else "{}",
            "fal_model_draft_enabled": draft_enabled,
        }

    is_htmx_req = is_htmx(request)
    layout = "fragments/base_fragment.html" if is_htmx_req else "layout.html"


    return templates.TemplateResponse(
        request,
        "admin.html",
        {
            "request": request,
            "model_configs": model_configs,
            "dimension_presets": dimension_presets,
            "categories": categories,
            "styles": styles,
            "enhancement_config": enhancement_config,
            "providers": provider_names,
            "provider_meta": provider_registry.provider_meta(),
            "users": users,
            "error": error or "",
            "message": message or "",
            "encryption_ready": encryption_ready,
            "active_admin_section": active_admin_section,
            "app_copyright_text": APP_COPYRIGHT_TEXT,
            "onboarding_reset_enabled": settings.auth_allow_onboarding_reset,
            "provider_api_key_info": provider_api_key_info,
            "upscaling_info": upscaling_info,
            "layout_template": layout,
        },
    )


@app.post("/admin/provider-api-keys/{provider}/update")
def admin_update_provider_api_key(
    request: Request,
    provider: str,
    api_key: str = Form(default=""),
    clear_api_key: bool = Form(default=False),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    provider = provider.strip().lower()
    if provider not in provider_registry.provider_names():
        raise HTTPException(status_code=404, detail="Unsupported provider")
    if provider not in model_config_service.PROVIDER_API_KEY_ATTR:
        raise HTTPException(status_code=404, detail="Provider does not support API key configuration")
    try:
        if clear_api_key:
            crud.delete_provider_api_key(session, provider)
        else:
            api_key_value = api_key.strip()
            if api_key_value:
                encrypted = model_config_service.encrypt_api_key(api_key_value)
                crud.upsert_provider_api_key(session, provider, encrypted)
    except ValueError as exc:
        return admin_redirect("apikeys", error=str(exc))
    return admin_redirect("apikeys", message="Saved")


@app.post("/admin/upscaling/fal")
def admin_update_fal_upscale_key(
    request: Request,
    api_key: str = Form(default=""),
    clear_api_key: bool = Form(default=False),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    """Save or clear the FAL.ai API key used for upscaling."""
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    try:
        if clear_api_key:
            crud.delete_provider_api_key(session, "fal")
        else:
            api_key_value = api_key.strip()
            if api_key_value:
                encrypted = model_config_service.encrypt_api_key(api_key_value)
                crud.upsert_provider_api_key(session, "fal", encrypted)
    except ValueError as exc:
        return admin_redirect("upscaling", error=str(exc))
    return admin_redirect("upscaling", message="Saved")


@app.post("/admin/fal-models")
@app.post("/admin/topaz-models")
def admin_create_topaz_model(
    request: Request,
    name: str = Form(...),
    fal_model_identifier: str = Form(..., alias="model_identifier"),
    params_json: str = Form(default="{}"),
    is_enabled: str = Form(default=""),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    """Create a named FAL upscale model configuration."""
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    enabled_value = str(is_enabled).strip().lower() in {"1", "true", "on", "yes"}
    try:
        name_value = normalize_model_config_name(name)
        identifier_value = normalize_fal_model_identifier(fal_model_identifier)
        params_value = parse_fal_model_params_json(params_json)
        crud.create_topaz_upscale_model(
            session,
            name=name_value,
            model_identifier=identifier_value,
            params_json=params_value,
            is_enabled=enabled_value,
        )
    except (ValueError, IntegrityError) as exc:
        return admin_redirect(
            "upscaling",
            error=str(exc),
            extra_params={
                "fal_model_create_open": "1",
                "fal_model_name": name,
                "fal_model_identifier": fal_model_identifier,
                "fal_model_params_json": params_json,
                "fal_model_is_enabled": "1" if enabled_value else "0",
            },
        )
    return admin_redirect("upscaling", message="Saved")


@app.post("/admin/fal-models/{topaz_model_id}/update")
@app.post("/admin/topaz-models/{topaz_model_id}/update")
def admin_update_topaz_model(
    request: Request,
    topaz_model_id: int,
    name: str = Form(...),
    fal_model_identifier: str = Form(..., alias="model_identifier"),
    params_json: str = Form(default="{}"),
    is_enabled: str = Form(default=""),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    """Update an existing FAL upscale model configuration."""
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    topaz_model = crud.get_topaz_upscale_model(session, topaz_model_id)
    if not topaz_model:
        raise HTTPException(status_code=404, detail="FAL model not found")
    enabled_value = str(is_enabled).strip().lower() in {"1", "true", "on", "yes"}
    try:
        name_value = normalize_model_config_name(name)
        identifier_value = normalize_fal_model_identifier(fal_model_identifier)
        params_value = parse_fal_model_params_json(params_json)
        crud.update_topaz_upscale_model(
            session,
            topaz_model,
            name=name_value,
            model_identifier=identifier_value,
            params_json=params_value,
            is_enabled=enabled_value,
        )
    except (ValueError, IntegrityError) as exc:
        return admin_redirect(
            "upscaling",
            error=str(exc),
            extra_params={
                "fal_model_edit_id": topaz_model.id,
                "fal_model_name": name,
                "fal_model_identifier": fal_model_identifier,
                "fal_model_params_json": params_json,
                "fal_model_is_enabled": "1" if enabled_value else "0",
            },
        )
    return admin_redirect("upscaling", message="Saved")


@app.post("/admin/fal-models/{topaz_model_id}/delete")
@app.post("/admin/topaz-models/{topaz_model_id}/delete")
def admin_delete_topaz_model(
    request: Request,
    topaz_model_id: int,
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    """Delete a FAL upscale model configuration."""
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    topaz_model = crud.get_topaz_upscale_model(session, topaz_model_id)
    if not topaz_model:
        raise HTTPException(status_code=404, detail="FAL model not found")
    crud.delete_topaz_upscale_model(session, topaz_model)
    return admin_redirect("upscaling", message="Deleted")


@app.post("/admin/dimension-presets")
def admin_create_dimension_preset(
    request: Request,
    name: str = Form(...),
    width: str = Form(...),
    height: str = Form(...),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    try:
        name_value = name.strip()
        if not name_value:
            raise ValueError("Preset name is required")
        width_value = parse_optional_int(width)
        height_value = parse_optional_int(height)
        if width_value is None or width_value <= 0:
            raise ValueError("Width must be greater than 0")
        if height_value is None or height_value <= 0:
            raise ValueError("Height must be greater than 0")

        crud.create_dimension_preset(
            session,
            name=name_value,
            width=width_value,
            height=height_value,
        )
    except (ValueError, IntegrityError) as exc:
        return admin_redirect("dimensions", error=str(exc))

    return admin_redirect("dimensions", message="Saved")


@app.post("/admin/dimension-presets/{preset_id}/update")
def admin_update_dimension_preset(
    request: Request,
    preset_id: int,
    name: str = Form(...),
    width: str = Form(...),
    height: str = Form(...),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    preset = crud.get_dimension_preset(session, preset_id)
    if not preset:
        raise HTTPException(status_code=404, detail="Dimension preset not found")

    try:
        name_value = name.strip()
        if not name_value:
            raise ValueError("Preset name is required")
        width_value = parse_optional_int(width)
        height_value = parse_optional_int(height)
        if width_value is None or width_value <= 0:
            raise ValueError("Width must be greater than 0")
        if height_value is None or height_value <= 0:
            raise ValueError("Height must be greater than 0")

        crud.update_dimension_preset(
            session,
            preset,
            name=name_value,
            width=width_value,
            height=height_value,
        )
    except (ValueError, IntegrityError) as exc:
        return admin_redirect("dimensions", error=str(exc))

    return admin_redirect("dimensions", message="Saved")


@app.post("/admin/dimension-presets/{preset_id}/delete")
def admin_delete_dimension_preset(
    request: Request,
    preset_id: int,
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    preset = crud.get_dimension_preset(session, preset_id)
    if not preset:
        raise HTTPException(status_code=404, detail="Dimension preset not found")

    crud.delete_dimension_preset(session, preset)
    return admin_redirect("dimensions", message="Deleted")


@app.post("/admin/categories")
def admin_create_category(
    request: Request,
    name: str = Form(...),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    try:
        name_value = normalize_category_name(name)
        crud.create_category(session, name=name_value)
    except (ValueError, IntegrityError) as exc:
        return admin_redirect("categories", error=str(exc))

    return admin_redirect("categories", message="Saved")


@app.post("/admin/categories/{category_id}/update")
def admin_update_category(
    request: Request,
    category_id: int,
    name: str = Form(...),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    category = crud.get_category(session, category_id)
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")

    try:
        name_value = normalize_category_name(name)
        crud.update_category(session, category, name=name_value)
    except (ValueError, IntegrityError) as exc:
        return admin_redirect("categories", error=str(exc))

    return admin_redirect("categories", message="Saved")


@app.post("/admin/categories/{category_id}/delete")
def admin_delete_category(
    request: Request,
    category_id: int,
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    category = crud.get_category(session, category_id)
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")

    crud.delete_category(session, category)
    return admin_redirect("categories", message="Deleted")


def _style_image_path(style_id: int) -> Path:
    """Return the absolute path where a style's thumbnail image is stored."""
    return (settings.data_dir / "styles" / f"{style_id}").with_suffix(".webp")


@app.get("/admin/styles/{style_id}/image")
def admin_style_image(
    style_id: int,
    session: Session = Depends(get_session),
) -> FileResponse:
    """Serve the thumbnail image for a style."""
    style = crud.get_style(session, style_id)
    if not style or not style.image_path:
        raise HTTPException(status_code=404, detail="Style image not found")
    image_path = _style_image_path(style_id)
    if not image_path.exists():
        raise HTTPException(status_code=404, detail="Style image file missing")
    return FileResponse(path=image_path, media_type="image/webp")


@app.post("/admin/styles")
def admin_create_style(
    request: Request,
    name: str = Form(...),
    description: str = Form(...),
    prompt: str = Form(...),
    image: UploadFile = File(default=None),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    """Create a new style with optional thumbnail image."""
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    try:
        name_value = normalize_style_name(name)
        description_value = normalize_style_description(description)
        prompt_value = normalize_style_prompt(prompt)

        style = crud.create_style(
            session,
            name=name_value,
            description=description_value,
            prompt=prompt_value,
            image_path=None,
        )

        # Handle optional image upload
        if image and image.filename:
            image_data = image.file.read()
            if image_data:
                content_type = (image.content_type or "").lower()
                if not content_type.startswith("image/"):
                    crud.delete_style(session, style)
                    raise ValueError("Style image must be a valid image file.")
                if len(image_data) > MAX_STYLE_IMAGE_BYTES:
                    crud.delete_style(session, style)
                    raise ValueError("Style image must be smaller than 5 MB.")
                img_path = _style_image_path(style.id)
                ensure_dir(img_path.parent)
                try:
                    with io.BytesIO(image_data) as buf:
                        pil_img = Image.open(buf)
                        pil_img = ImageOps.exif_transpose(pil_img)
                        pil_img = pil_img.convert("RGB")
                        thumb_size = min(pil_img.width, pil_img.height, 256)
                        pil_img.thumbnail((thumb_size, thumb_size), Image.LANCZOS)
                        out_buf = io.BytesIO()
                        pil_img.save(out_buf, format="WEBP", quality=85)
                        img_path.write_bytes(out_buf.getvalue())
                except Exception:
                    raise ValueError("Failed to process the style image.")
                crud.update_style(session, style, image_path=img_path.as_posix())

    except (ValueError, IntegrityError) as exc:
        return admin_redirect("styles", error=str(exc))

    return admin_redirect("styles", message="Saved")


@app.post("/admin/styles/{style_id}/update")
def admin_update_style(
    request: Request,
    style_id: int,
    name: str = Form(...),
    description: str = Form(...),
    prompt: str = Form(...),
    image: UploadFile = File(default=None),
    clear_image: bool = Form(default=False),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    """Update an existing style."""
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    style = crud.get_style(session, style_id)
    if not style:
        raise HTTPException(status_code=404, detail="Style not found")

    try:
        name_value = normalize_style_name(name)
        description_value = normalize_style_description(description)
        prompt_value = normalize_style_prompt(prompt)

        new_image_path = style.image_path

        if clear_image:
            # Remove existing image file if present
            if style.image_path:
                old_img = _style_image_path(style_id)
                if old_img.exists():
                    old_img.unlink(missing_ok=True)
            new_image_path = None
        elif image and image.filename:
            image_data = image.file.read()
            if image_data:
                content_type = (image.content_type or "").lower()
                if not content_type.startswith("image/"):
                    raise ValueError("Style image must be a valid image file.")
                if len(image_data) > MAX_STYLE_IMAGE_BYTES:
                    raise ValueError("Style image must be smaller than 5 MB.")
                img_path = _style_image_path(style_id)
                ensure_dir(img_path.parent)
                try:
                    with io.BytesIO(image_data) as buf:
                        pil_img = Image.open(buf)
                        pil_img = ImageOps.exif_transpose(pil_img)
                        pil_img = pil_img.convert("RGB")
                        thumb_size = min(pil_img.width, pil_img.height, 256)
                        pil_img.thumbnail((thumb_size, thumb_size), Image.LANCZOS)
                        out_buf = io.BytesIO()
                        pil_img.save(out_buf, format="WEBP", quality=85)
                        img_path.write_bytes(out_buf.getvalue())
                except Exception:
                    raise ValueError("Failed to process the style image.")
                new_image_path = img_path.as_posix()

        crud.update_style(
            session,
            style,
            name=name_value,
            description=description_value,
            prompt=prompt_value,
            image_path=new_image_path,
        )
    except (ValueError, IntegrityError) as exc:
        return admin_redirect("styles", error=str(exc))

    return admin_redirect("styles", message="Saved")


@app.post("/admin/styles/{style_id}/delete")
def admin_delete_style(
    request: Request,
    style_id: int,
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    """Delete a style and its associated image if present."""
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    style = crud.get_style(session, style_id)
    if not style:
        raise HTTPException(status_code=404, detail="Style not found")

    # Remove image file if present
    if style.image_path:
        img_path = _style_image_path(style_id)
        if img_path.exists():
            img_path.unlink(missing_ok=True)

    crud.delete_style(session, style)
    return admin_redirect("styles", message="Deleted")


@app.get("/admin/styles/export")
def admin_export_styles(
    request: Request,
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Export all styles as a JSON file."""
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    styles = crud.list_styles(session)
    export_data = [
        {
            "name": s.name,
            "description": s.description,
            "prompt": s.prompt,
        }
        for s in styles
    ]
    filename = f"lumigen-styles-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.json"
    return JSONResponse(
        content=export_data,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.get("/admin/styles/export-zip")
def admin_export_styles_zip(
    request: Request,
    session: Session = Depends(get_session),
) -> Response:
    """Export all styles including thumbnails as a Zip archive."""
    denied = require_admin_or_redirect(request)
    if denied:
        return denied

    styles_dir = settings.data_dir / "styles"
    zip_content = export_styles_zip(session, styles_dir)

    filename = f"lumigen-styles-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.zip"
    return Response(
        content=zip_content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/admin/styles/import-zip")
def admin_import_styles_zip(
    request: Request,
    file: UploadFile = File(...),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    """Import styles and thumbnails from a Zip archive."""
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied

    try:
        content = file.file.read()
        styles_dir = settings.data_dir / "styles"
        import_result = import_styles_zip(
            session, content, styles_dir, conflict_strategy="overwrite"
        )

        message = (
            f"Imported {import_result.created} new styles and "
            f"updated {import_result.updated} existing styles from Zip."
        )
        return admin_redirect("styles", message=message)
    except Exception as exc:
        return admin_redirect("styles", error=f"Failed to import Zip: {exc}")


@app.post("/admin/styles/import")
def admin_import_styles(
    request: Request,
    file: UploadFile = File(...),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    """Import styles from a JSON file."""
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied

    try:
        content = file.file.read()
        data = json.loads(content)
        if not isinstance(data, list):
            raise ValueError("Import data must be a JSON list of styles")

        count_updated = 0
        count_created = 0

        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            if not name:
                continue

            description = str(item.get("description", "")).strip()
            prompt = str(item.get("prompt", "")).strip()

            name_val = normalize_style_name(name)
            desc_val = normalize_style_description(description)
            prompt_val = normalize_style_prompt(prompt)

            existing = crud.get_style_by_name(session, name_val)
            if existing:
                crud.update_style(
                    session,
                    existing,
                    description=desc_val,
                    prompt=prompt_val,
                )
                count_updated += 1
            else:
                crud.create_style(
                    session,
                    name=name_val,
                    description=desc_val,
                    prompt=prompt_val,
                )
                count_created += 1

        message = f"Imported {count_created} new styles and updated {count_updated} existing styles."
        return admin_redirect("styles", message=message)
    except (ValueError, json.JSONDecodeError) as exc:
        return admin_redirect("styles", error=f"Failed to import styles: {exc}")


@app.post("/admin/styles/{style_id}/generate-image")
def admin_generate_style_image(
    request: Request,
    style_id: int,
    background_tasks: BackgroundTasks,
    selected_model_config_id: int = Form(..., alias="model_config_id"),
    prompt: str = Form(default=""),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    """Trigger a generation job for a style thumbnail."""
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied

    style = crud.get_style(session, style_id)
    if not style:
        raise HTTPException(status_code=404, detail="Style not found")

    model_config = crud.get_model_config(session, selected_model_config_id)
    if not model_config:
        raise HTTPException(status_code=404, detail="Model configuration not found")

    generation = generation_service.create_generation_for_style(
        session, style, model_config, (prompt or style.prompt).strip()
    )
    generation_service.enqueue(background_tasks, generation.id)

    return templates.TemplateResponse(
        request,
        "fragments/admin_style_generation_status.html",
        {
            "request": request,
            "generation": generation,
            "style": style,
            "model_configs": crud.list_model_configs(session),
        },
    )


@app.get("/admin/styles/generation-status/{generation_id}")
def admin_style_generation_status(
    request: Request,
    generation_id: int,
    session: Session = Depends(get_session),
) -> HTMLResponse:
    """Check status of a style generation job."""
    denied = require_admin_or_redirect(request)
    if denied:
        return denied

    generation = crud.get_generation(session, generation_id)
    if not generation:
        raise HTTPException(status_code=404, detail="Generation not found")

    style_id = generation.request_snapshot_json.get("style_id")
    style = crud.get_style(session, style_id) if style_id else None

    return templates.TemplateResponse(
        request,
        "fragments/admin_style_generation_status.html",
        {
            "request": request,
            "generation": generation,
            "style": style,
            "model_configs": crud.list_model_configs(session),
        },
    )


@app.post("/admin/model-configs")
def admin_create_model_config(
    request: Request,
    name: str = Form(...),
    provider: str = Form(...),
    model: str = Form(...),
    enhancement_prompt: str = Form(default=""),
    api_key: str = Form(default=""),
    use_custom_api_key: bool = Form(default=False),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    provider = provider.strip()
    if provider not in provider_registry.provider_names():
        raise HTTPException(status_code=404, detail="Unsupported provider")

    try:
        name_value = normalize_model_config_name(name)

        # Validate model is required
        model_value = model.strip()
        if not model_value:
            raise ValueError("Model is required")

        # Validate API key if custom key is enabled
        api_key_encrypted = None
        api_key_value = api_key.strip()
        if use_custom_api_key:
            if not api_key_value:
                raise ValueError("API key is required when using custom API key")
            api_key_encrypted = model_config_service.encrypt_api_key(api_key_value)

        crud.create_model_config(
            session,
            name=name_value,
            provider=provider,
            model=model_value,
            enhancement_prompt=enhancement_prompt.strip() or None,
            api_key_encrypted=api_key_encrypted,
            use_custom_api_key=use_custom_api_key,
        )
    except (ValueError, IntegrityError) as exc:
        return admin_redirect("models", error=str(exc))

    return admin_redirect("models", message="Saved")


@app.post("/admin/model-configs/{model_config_id}/update")
def admin_update_model_config(
    request: Request,
    model_config_id: int,
    name: str = Form(...),
    provider: str = Form(...),
    model: str = Form(...),
    enhancement_prompt: str = Form(default=""),
    api_key: str = Form(default=""),
    use_custom_api_key: bool = Form(default=False),
    clear_api_key: bool = Form(default=False),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    provider = provider.strip()
    if provider not in provider_registry.provider_names():
        raise HTTPException(status_code=404, detail="Unsupported provider")

    config = crud.get_model_config(session, model_config_id)
    if not config:
        raise HTTPException(status_code=404, detail="Model configuration not found")

    try:
        name_value = normalize_model_config_name(name)

        # Validate model is required
        model_value = model.strip()
        if not model_value:
            raise ValueError("Model is required")

        # Handle API key based on use_custom_api_key flag
        api_key_encrypted = None
        if use_custom_api_key:
            if clear_api_key:
                api_key_encrypted = None
            else:
                api_key_value = api_key.strip()
                if api_key_value:
                    api_key_encrypted = model_config_service.encrypt_api_key(api_key_value)
                elif config.api_key_encrypted:
                    # Keep existing key if no new key provided
                    api_key_encrypted = config.api_key_encrypted

        crud.update_model_config(
            session,
            config,
            name=name_value,
            provider=provider,
            model=model_value,
            enhancement_prompt=enhancement_prompt.strip() or None,
            api_key_encrypted=api_key_encrypted,
            use_custom_api_key=use_custom_api_key,
        )
    except (ValueError, IntegrityError) as exc:
        return admin_redirect("models", error=str(exc))

    return admin_redirect("models", message="Saved")


@app.post("/admin/model-configs/{model_config_id}/delete")
def admin_delete_model_config(
    request: Request,
    model_config_id: int,
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    config = crud.get_model_config(session, model_config_id)
    if not config:
        raise HTTPException(status_code=404, detail="Model configuration not found")

    crud.delete_model_config(session, config)
    return admin_redirect("models", message="Deleted")


@app.post("/admin/enhancement")
def admin_update_enhancement(
    request: Request,
    provider: str = Form(...),
    model: str = Form(...),
    api_key: str = Form(default=""),
    clear_api_key: bool = Form(default=False),
    default_enhancement_prompt: str = Form(default=""),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    print("DEBUG: admin_update_enhancement called")
    print(f"DEBUG: provider={provider}")
    print(f"DEBUG: model={model}")
    print(f"DEBUG: default_enhancement_prompt='{default_enhancement_prompt}'")

    provider = provider.strip()
    if provider not in provider_registry.provider_names():
        raise HTTPException(status_code=404, detail="Unsupported provider")
    try:
        existing = crud.get_enhancement_config(session)
        api_key_encrypted = existing.api_key_encrypted if existing else None
        if clear_api_key:
            api_key_encrypted = None
        else:
            api_key_value = api_key.strip()
            if api_key_value:
                api_key_encrypted = model_config_service.encrypt_api_key(api_key_value)

        print(f"DEBUG: calling upsert_enhancement_config with prompt='{default_enhancement_prompt.strip() or None}'")
        crud.upsert_enhancement_config(
            session,
            provider=provider,
            model=model.strip(),
            api_key_encrypted=api_key_encrypted,
            default_enhancement_prompt=default_enhancement_prompt.strip() or None,
        )
    except (ValueError, IntegrityError) as exc:
        return admin_redirect("enhancement", error=str(exc))

    return admin_redirect("enhancement", message="Saved")


@app.post("/admin/users")
def admin_create_user(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    role: str = Form(default=USER_ROLE),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied

    username_value = (username or "").strip()
    if len(username_value) < 3:
        return admin_redirect("users", error="Username must be at least 3 characters")
    try:
        role_value = normalize_user_role(role)
        password_hash = auth_service.hash_password(password)
        crud.create_user(
            session,
            username=username_value,
            password_hash=password_hash,
            role=role_value,
            is_active=True,
        )
    except (ValueError, IntegrityError) as exc:
        return admin_redirect("users", error=str(exc))
    return admin_redirect("users", message="User created")


@app.post("/admin/users/{user_id}/update")
def admin_update_user(
    request: Request,
    user_id: int,
    role: str = Form(...),
    password: str = Form(default=""),
    is_active: bool = Form(default=False),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied

    user = crud.get_user(session, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    try:
        role_value = normalize_user_role(role)
        fields: dict[str, Any] = {"role": role_value, "is_active": is_active}
        password_value = (password or "").strip()
        if password_value:
            fields["password_hash"] = auth_service.hash_password(password_value)

        active_admin_count = crud.count_admin_users(session, active_only=True)
        removing_active_admin = (
            user.role == ADMIN_ROLE and user.is_active and (role_value != ADMIN_ROLE or not is_active)
        )
        if removing_active_admin and active_admin_count <= 1:
            return admin_redirect("users", error="At least one active admin must remain")

        crud.update_user(session, user, **fields)
    except ValueError as exc:
        return admin_redirect("users", error=str(exc))

    return admin_redirect("users", message="User updated")


@app.post("/admin/users/{user_id}/delete")
def admin_delete_user(
    request: Request,
    user_id: int,
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied

    user = crud.get_user(session, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    acting_user_id = get_session_user_id(request)
    if acting_user_id and acting_user_id == user.id:
        return admin_redirect("users", error="You cannot delete your own user")

    if user.role == ADMIN_ROLE and user.is_active and crud.count_admin_users(session, active_only=True) <= 1:
        return admin_redirect("users", error="At least one active admin must remain")

    crud.delete_user(session, user)
    return admin_redirect("users", message="User deleted")


@app.post("/admin/dev/reset-onboarding")
def admin_reset_onboarding(
    request: Request,
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return denied
    if not settings.auth_allow_onboarding_reset:
        raise HTTPException(status_code=404, detail="Not found")

    crud.delete_all_users(session)
    clear_auth_session(request)
    return RedirectResponse(url="/login?message=Onboarding+reset", status_code=303)


# ---------------------------------------------------------------------------
# Admin import / export
# ---------------------------------------------------------------------------

_EXPORT_TYPE_PARAM = Query(default="all")


@app.get("/admin/export")
def admin_export(
    request: Request,
    export_type: str = _EXPORT_TYPE_PARAM,
    session: Session = Depends(get_session),
) -> Response:
    """Download a JSON export of Profiles, Models, Styles, or all three combined.

    The ``export_type`` query parameter controls what is exported:
    ``profiles``, ``models``, ``styles``, or ``all`` (default).
    """
    denied = require_admin_or_redirect(request)
    if denied:
        return denied

    valid_types = {"profiles", "models", "styles", "styles_zip", "all"}
    export_type = (export_type or "all").strip().lower()
    if export_type not in valid_types:
        export_type = "all"

    if export_type == "profiles":
        payload = export_profiles(session)
        filename = "lumigen-profiles.json"
        content = json.dumps(payload, indent=2, ensure_ascii=False)
        return Response(
            content=content,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    elif export_type == "models":
        payload = export_models(session)
        filename = "lumigen-models.json"
        content = json.dumps(payload, indent=2, ensure_ascii=False)
        return Response(
            content=content,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    elif export_type == "styles":
        payload = export_styles(session)
        filename = "lumigen-styles.json"
        content = json.dumps(payload, indent=2, ensure_ascii=False)
        return Response(
            content=content,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    elif export_type == "styles_zip":
        styles_dir = settings.data_dir / "styles"
        zip_content = export_styles_zip(session, styles_dir)
        filename = f"lumigen-styles-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.zip"
        return Response(
            content=zip_content,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    else:
        payload = export_all(session)
        filename = "lumigen-export.json"
        content = json.dumps(payload, indent=2, ensure_ascii=False)
        return Response(
            content=content,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )


@app.post("/admin/import")
async def admin_import(
    request: Request,
    file: UploadFile = File(...),
    conflict_strategy: str = Form(default="skip"),
    dry_run: bool = Form(default=False),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Import Profiles, Models, and/or Styles from a previously exported JSON file.

    Accepts ``conflict_strategy`` of ``skip``, ``overwrite``, or ``rename``.
    When ``dry_run`` is *true* no database changes are committed and a full
    preview summary is returned.
    """
    validate_csrf_or_raise(request, csrf_token)
    denied = require_admin_or_redirect(request)
    if denied:
        return JSONResponse({"error": "Admin access required."}, status_code=403)

    if conflict_strategy not in {"skip", "overwrite", "rename"}:
        return JSONResponse(
            {"error": f"Invalid conflict_strategy '{conflict_strategy}'."},
            status_code=400,
        )

    raw_bytes = await file.read()
    try:
        payload = json.loads(raw_bytes)
    except json.JSONDecodeError as exc:
        return JSONResponse(
            {"error": f"Invalid JSON at line {exc.lineno}, column {exc.colno}."},
            status_code=400,
        )
    except UnicodeDecodeError:
        return JSONResponse(
            {"error": "File contains invalid characters; ensure it is UTF-8 encoded."},
            status_code=400,
        )

    validation_error, _version, profiles_list, models_list, styles_list = validate_import_payload(payload)
    if validation_error is not None:
        return JSONResponse({"error": validation_error}, status_code=400)

    results = []
    if models_list:
        results.append(
            import_models(session, models_list, conflict_strategy, dry_run=dry_run).to_dict()
        )
    if profiles_list:
        results.append(
            import_profiles(session, profiles_list, conflict_strategy, dry_run=dry_run).to_dict()
        )
    if styles_list:
        results.append(
            import_styles(session, styles_list, conflict_strategy, dry_run=dry_run).to_dict()
        )

    if not results:
        return JSONResponse(
            {
                "dry_run": dry_run,
                "results": [],
                "message": "No importable entities found in the uploaded file.",
            }
        )

    return JSONResponse({"dry_run": dry_run, "results": results})


@app.post("/api/enhance", response_class=JSONResponse)
async def enhance_prompt(
    request: Request,
    session: Session = Depends(get_session),
) -> JSONResponse:
    csrf_header = request.headers.get("X-CSRF-Token")
    if not is_csrf_valid(request, csrf_header):
        return JSONResponse({"prompt": "", "error": "Invalid CSRF token."}, status_code=403)

    payload = await request.json()
    prompt = str(payload.get("prompt") or "").strip()
    model_config_id = payload.get("model_config_id")
    if not prompt:
        return JSONResponse(
            {"prompt": "", "error": "Prompt is required."}, status_code=400
        )

    model_config = None
    if isinstance(model_config_id, int):
        model_config = crud.get_model_config(session, model_config_id)

    enhancement_prompt = None
    if model_config and model_config.enhancement_prompt:
        enhancement_prompt = model_config.enhancement_prompt

    try:
        enhanced = await enhancement_service.enhance(prompt, enhancement_prompt)
        return JSONResponse({"prompt": enhanced, "error": None})
    except ValueError as exc:
        return JSONResponse({"prompt": "", "error": str(exc)}, status_code=400)


@app.post("/api/session-preferences", response_class=JSONResponse)
async def update_session_preferences(
    request: Request,
    session: Session = Depends(get_session),
) -> JSONResponse:
    csrf_header = request.headers.get("X-CSRF-Token")
    if not is_csrf_valid(request, csrf_header):
        return JSONResponse({"success": False, "error": "Invalid CSRF token"}, status_code=403)

    payload = await request.json()
    chat_session_id = str(payload.get("chat_session_id") or "").strip()

    if not chat_session_id or chat_session_id in {"all", "new"}:
        return JSONResponse(
            {"success": False, "error": "Invalid session ID"}, status_code=400
        )

    last_profile_id = payload.get("last_profile_id")
    last_model_config_id = payload.get("last_model_config_id")
    last_thumb_size = payload.get("last_thumb_size")
    selected_style_ids = payload.get("selected_style_ids")
    last_llm_model = payload.get("last_llm_model")

    # Validate profile_id if provided
    if last_profile_id is not None:
        if not isinstance(last_profile_id, int) or last_profile_id <= 0:
            return JSONResponse(
                {"success": False, "error": "Invalid profile ID"}, status_code=400
            )

    # Validate model_config_id if provided
    if last_model_config_id is not None:
        if not isinstance(last_model_config_id, int) or last_model_config_id <= 0:
            return JSONResponse(
                {"success": False, "error": "Invalid model config ID"}, status_code=400
            )

    # Validate thumb_size if provided
    if last_thumb_size is not None:
        if last_thumb_size not in {"sm", "md", "lg"}:
            return JSONResponse(
                {"success": False, "error": "Invalid thumb size"}, status_code=400
            )

    # Validate last_llm_model if provided
    if last_llm_model is not None:
        if not isinstance(last_llm_model, str):
            return JSONResponse(
                {"success": False, "error": "Invalid LLM model"}, status_code=400
            )

    selected_style_ids_csv: str | None = None
    if selected_style_ids is not None:
        if not isinstance(selected_style_ids, str):
            return JSONResponse(
                {"success": False, "error": "Invalid selected style IDs"}, status_code=400
            )
        selected_style_ids_csv = ",".join(
            str(style_id) for style_id in _parse_style_ids_csv(selected_style_ids)
        )

    upsert_kwargs: dict[str, Any] = {
        "chat_session_id": chat_session_id,
        "last_profile_id": last_profile_id,
        "last_thumb_size": last_thumb_size,
    }
    if last_model_config_id is not None:
        upsert_kwargs["last_model_config_id"] = last_model_config_id
    if selected_style_ids is not None:
        upsert_kwargs["selected_style_ids"] = selected_style_ids_csv
    if last_llm_model is not None:
        upsert_kwargs["last_llm_model"] = last_llm_model.strip()

    crud.upsert_chat_session_preferences(session, **upsert_kwargs)
    return JSONResponse({"success": True, "error": None})


@app.get("/api/session-input-images", response_class=JSONResponse)
def list_session_input_images(
    chat_session_id: str = Query(...),
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Return DB-persisted session input images for one chat session."""
    token = (chat_session_id or "").strip()
    if not token or token in {"new", "all"}:
        return JSONResponse({"success": False, "error": "Invalid session ID", "items": []}, status_code=400)

    rows = crud.list_session_input_images(session, token)
    return JSONResponse(
        {
            "success": True,
            "error": None,
            "items": [_session_input_item_payload(row) for row in rows],
        }
    )


@app.post("/api/session-input-images/upload", response_class=JSONResponse)
async def upload_session_input_image(
    request: Request,
    chat_session_id: str = Form(...),
    input_image: UploadFile = File(...),
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Persist one uploaded input image for a chat session and return preview metadata."""
    csrf_header = request.headers.get("X-CSRF-Token")
    if not is_csrf_valid(request, csrf_header):
        return JSONResponse({"success": False, "error": "Invalid CSRF token"}, status_code=403)

    token = (chat_session_id or "").strip()
    if not token or token in {"new", "all"}:
        return JSONResponse({"success": False, "error": "Invalid session ID"}, status_code=400)

    existing = crud.list_session_input_images(session, token)
    if len(existing) >= MAX_INPUT_IMAGES:
        return JSONResponse(
            {"success": False, "error": f"Upload up to {MAX_INPUT_IMAGES} input images."},
            status_code=400,
        )

    content_type = _sanitize_mime_type(input_image.content_type)
    if not content_type.startswith("image/"):
        return JSONResponse({"success": False, "error": "Input images must be valid image files."}, status_code=400)

    data = await input_image.read()
    if not data:
        return JSONResponse({"success": False, "error": "Uploaded image is empty."}, status_code=400)
    if MAX_UPLOAD_BYTES is not None and len(data) > MAX_UPLOAD_BYTES:
        return JSONResponse(
            {"success": False, "error": f"Upload exceeds the {settings.max_upload_size_mb} MB size limit."},
            status_code=400,
        )

    # Auto-rotate / transpose EXIF orientation if applicable
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = img.format or "JPEG"
            transposed = ImageOps.exif_transpose(img)
            buffer = io.BytesIO()
            transposed.save(buffer, format=fmt)
            data = buffer.getvalue()
    except Exception as exc:
        logger.warning(f"Failed to auto-rotate uploaded image: {exc}")

    crud.upsert_chat_session_preferences(session, chat_session_id=token)

    session_subdir = _session_input_subdir(token)
    file_stem = uuid.uuid4().hex
    ext = _guess_extension(input_image.filename, content_type)
    original_rel = (session_subdir / f"{file_stem}.{ext}").as_posix()
    base_dir = _session_input_base_dir()
    original_abs = storage_service.resolve_managed_path(base_dir, original_rel)
    storage_service.write_bytes_atomic(original_abs, data)

    thumbnail_rel = thumbnail_service.create_thumbnail(base_dir, original_rel)

    row = crud.create_session_input_image(
        session,
        chat_session_id=token,
        source_type="uploaded",
        sort_index=len(existing),
        asset_id=None,
        original_file_path=original_rel,
        thumbnail_file_path=thumbnail_rel.as_posix(),
        file_name=input_image.filename or f"input.{ext}",
        mime_type=content_type,
    )

    return JSONResponse({"success": True, "error": None, "item": _session_input_item_payload(row)})


@app.post("/api/session-input-images/asset", response_class=JSONResponse)
async def add_asset_as_session_input_image(
    request: Request,
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Persist an existing asset as a session input image reference."""
    csrf_header = request.headers.get("X-CSRF-Token")
    if not is_csrf_valid(request, csrf_header):
        return JSONResponse({"success": False, "error": "Invalid CSRF token"}, status_code=403)

    payload = await request.json()
    token = str(payload.get("chat_session_id") or "").strip()
    asset_id = payload.get("asset_id")
    if not token or token in {"new", "all"}:
        return JSONResponse({"success": False, "error": "Invalid session ID"}, status_code=400)
    if not isinstance(asset_id, int) or asset_id <= 0:
        return JSONResponse({"success": False, "error": "Invalid asset ID"}, status_code=400)

    asset = crud.get_asset(session, asset_id, with_generation=True)
    if not asset or not asset.generation:
        return JSONResponse({"success": False, "error": "Asset not found"}, status_code=404)

    existing = crud.list_session_input_images(session, token)
    if len(existing) >= MAX_INPUT_IMAGES:
        return JSONResponse(
            {"success": False, "error": f"Upload up to {MAX_INPUT_IMAGES} input images."},
            status_code=400,
        )

    already_exists = any(
        row.source_type == "asset" and row.asset_id == asset_id for row in existing
    )
    if already_exists:
        return JSONResponse({"success": True, "error": None, "item": None})

    crud.upsert_chat_session_preferences(session, chat_session_id=token)
    row = crud.create_session_input_image(
        session,
        chat_session_id=token,
        source_type="asset",
        sort_index=len(existing),
        asset_id=asset.id,
        original_file_path=None,
        thumbnail_file_path=None,
        file_name=f"asset_{asset.id}",
        mime_type=asset.mime,
    )
    return JSONResponse({"success": True, "error": None, "item": _session_input_item_payload(row)})


@app.post("/api/session-input-images/remove", response_class=JSONResponse)
async def remove_session_input_image(
    request: Request,
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Remove one session input image and delete associated temp files if needed."""
    csrf_header = request.headers.get("X-CSRF-Token")
    if not is_csrf_valid(request, csrf_header):
        return JSONResponse({"success": False, "error": "Invalid CSRF token"}, status_code=403)

    payload = await request.json()
    row_id = payload.get("session_input_image_id")
    token = str(payload.get("chat_session_id") or "").strip()
    if not isinstance(row_id, int) or row_id <= 0:
        return JSONResponse({"success": False, "error": "Invalid input image ID"}, status_code=400)

    row = crud.get_session_input_image(session, row_id)
    if not row:
        return JSONResponse({"success": True, "error": None})
    if token and row.chat_session_id != token:
        return JSONResponse({"success": False, "error": "Session mismatch"}, status_code=400)

    _delete_temp_session_input_files(row)
    crud.delete_session_input_image(session, row)
    return JSONResponse({"success": True, "error": None})


@app.post("/api/session-input-images/clear", response_class=JSONResponse)
async def clear_session_input_images(
    request: Request,
    session: Session = Depends(get_session),
) -> JSONResponse:
    """Clear all session input images and temp files for one chat session."""
    csrf_header = request.headers.get("X-CSRF-Token")
    if not is_csrf_valid(request, csrf_header):
        return JSONResponse({"success": False, "error": "Invalid CSRF token"}, status_code=403)

    payload = await request.json()
    token = str(payload.get("chat_session_id") or "").strip()
    if not token or token in {"new", "all"}:
        return JSONResponse({"success": False, "error": "Invalid session ID"}, status_code=400)

    rows = crud.list_session_input_images(session, token)
    for row in rows:
        _delete_temp_session_input_files(row)
    crud.clear_session_input_images(session, token)
    return JSONResponse({"success": True, "error": None})


@app.get("/api/session-input-images/{session_input_image_id}/thumb")
def session_input_image_thumb(
    session_input_image_id: int,
    session: Session = Depends(get_session),
) -> FileResponse:
    """Serve thumbnail image for one persisted session input image."""
    row = crud.get_session_input_image(session, session_input_image_id)
    if not row:
        raise HTTPException(status_code=404, detail="Session input image not found")

    if row.source_type == "asset" and row.asset_id:
        asset = crud.get_asset(session, row.asset_id, with_generation=True)
        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")
        thumb_path = generation_service.asset_absolute_path(asset, which="thumbnail")
        if not thumb_path.exists():
            raise HTTPException(status_code=404, detail="Thumbnail missing")
        return FileResponse(path=thumb_path, media_type="image/webp")

    if not row.thumbnail_file_path:
        raise HTTPException(status_code=404, detail="Thumbnail missing")
    thumb_path = storage_service.resolve_managed_path(
        _session_input_base_dir(),
        row.thumbnail_file_path,
    )
    if not thumb_path.exists():
        raise HTTPException(status_code=404, detail="Thumbnail missing")
    return FileResponse(path=thumb_path, media_type="image/webp")


@app.get("/api/sessions", response_class=JSONResponse)
def list_sessions(
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=SESSION_PAGE_SIZE, ge=1, le=50),
    artbook_filter: str = Query(default="all"),
    artbook_name_query: str = Query(default=""),
    session: Session = Depends(get_session),
) -> JSONResponse:
    """API endpoint to fetch paginated sessions with time categories."""
    session_items, has_more = build_session_items(
        session,
        offset=offset,
        limit=limit,
        max_days=SESSION_MAX_DAYS,
        artbook_filter=normalize_artbook_filter(artbook_filter),
        artbook_name_query=normalize_artbook_name_query(artbook_name_query),
    )
    return JSONResponse({
        "sessions": session_items,
        "has_more": has_more,
        "offset": offset,
        "limit": limit,
    })


@app.get("/sessions/list-fragment", response_class=HTMLResponse)
def list_sessions_fragment(
    request: Request,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=SESSION_PAGE_SIZE, ge=1, le=50),
    prev_category: str = Query(default=""),
    active_conversation: str = Query(default="new"),
    workspace_view: str = Query(default="chat"),
    artbook_filter: str = Query(default="all"),
    artbook_name_query: str = Query(default=""),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    active_artbook_filter = normalize_artbook_filter(artbook_filter)
    active_artbook_name_query = normalize_artbook_name_query(artbook_name_query)
    session_items, session_has_more = build_session_items(
        session,
        offset=offset,
        limit=limit,
        max_days=SESSION_MAX_DAYS,
        artbook_filter=active_artbook_filter,
        artbook_name_query=active_artbook_name_query,
    )
    next_offset = offset + len(session_items)
    next_prev_category = prev_category
    if session_items:
        next_prev_category = str(session_items[-1].get("time_category") or "")

    safe_workspace_view = (workspace_view or "chat").strip().lower()
    if safe_workspace_view not in {"chat", "profiles", "gallery", "admin"}:
        safe_workspace_view = "chat"

    return templates.TemplateResponse(
        request,
        "fragments/session_items_chunk.html",
        {
            "request": request,
            "session_items": session_items,
            "session_has_more": session_has_more,
            "session_next_offset": next_offset,
            "session_prev_category": prev_category,
            "session_next_prev_category": next_prev_category,
            "active_conversation": active_conversation,
            "workspace_view": safe_workspace_view,
            "artbook_filter": active_artbook_filter,
            "artbook_name_query": active_artbook_name_query,
        },
    )


@app.get("/profiles/new", response_class=HTMLResponse)
def new_profile_page(
    _request: Request,
    error: str | None = Query(default=None),
) -> HTMLResponse:
    params: dict[str, str] = {"workspace_view": "profiles", "create": "1"}
    if error:
        params["error"] = error
    return RedirectResponse(url=f"/?{urlencode(params)}", status_code=303)


@app.get("/profiles", response_class=HTMLResponse)
def profiles_page(
    request: Request,
    create: bool = Query(default=False),
    edit_id: int | None = Query(default=None),
    error: str | None = Query(default=None),
    session: Session = Depends(get_session),
) -> Any:
    if is_spa_request(request):
        return serve_spa_index()
    if templates is None:
        return spa_fallback_response()

    profiles = crud.list_profiles(session)
    model_configs = crud.list_model_configs(session)
    categories = crud.list_categories(session)
    open_edit_id: int | None = None
    if edit_id is not None and crud.get_profile(session, edit_id):
        open_edit_id = edit_id
    fal_key = model_config_service.get_default_api_key("fal")

    is_htmx_req = is_htmx(request)
    layout = "fragments/base_fragment.html" if is_htmx_req else "layout.html"


    return templates.TemplateResponse(
        request,
        "profiles.html",
        {
            "request": request,
            "profiles": profiles,
            "model_configs": model_configs,
            "categories": categories,
            "upscale_ready": upscale_service.is_available(),
            "upscale_models": upscale_service.list_available_models(),
            "fal_upscale_models": crud.list_topaz_upscale_models(
                session, enabled_only=False
            ),
            "topaz_upscale_models": crud.list_topaz_upscale_models(
                session, enabled_only=False
            ),
            "fal_upscale_ready": bool(fal_key),
            "error": error,
            "open_create_dialog": create,
            "open_edit_id": open_edit_id,
            "layout_template": layout,
        },
    )


@app.get("/profiles/{profile_id}/edit", response_class=HTMLResponse)
def edit_profile_page(
    _request: Request,
    profile_id: int,
    error: str | None = Query(default=None),
) -> HTMLResponse:
    params: dict[str, str] = {"workspace_view": "profiles", "edit_id": str(profile_id)}
    if error:
        params["error"] = error
    return RedirectResponse(url=f"/?{urlencode(params)}", status_code=303)


@app.post("/profiles")
def create_profile(
    request: Request,
    name: str = Form(...),
    selected_model_config_id: str = Form(default="", alias="model_config_id"),
    base_prompt: str = Form(default=""),
    width: str = Form(default=""),
    height: str = Form(default=""),
    openrouter_aspect_ratio: str = Form(default=""),
    openrouter_image_size: str = Form(default=""),
    fal_aspect_ratio: str = Form(default=""),
    fal_resolution: str = Form(default=""),
    fal_image_size: str = Form(default=""),
    fal_extra_params: str = Form(default=""),
    extra_params: str = Form(default=""),
    n_images: int = Form(default=1),
    seed: str = Form(default=""),
    output_format: str = Form(default="png"),
    upscale_choice: str = Form(default=""),
    upscale_provider: str = Form(default=""),
    upscale_model: str = Form(default=""),
    category_ids: list[int] = Form(default=[]),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    try:
        name_value = normalize_profile_name(name)
        model_config_value = parse_optional_int(selected_model_config_id)
        provider_value: str | None = None
        model_value: str | None = None
        model_cfg_id: int | None = None
        if model_config_value is not None:
            model_config = crud.get_model_config(session, model_config_value)
            if model_config:
                provider_value = model_config.provider
                model_value = model_config.model
                model_cfg_id = model_config.id

        width_value = parse_optional_int(width)
        height_value = parse_optional_int(height)
        if openrouter_aspect_ratio or openrouter_image_size or provider_value == "openrouter":
            width_value = None
            height_value = None
        else:
            if width_value is not None and width_value <= 0:
                raise ValueError("Width must be greater than 0")
            if height_value is not None and height_value <= 0:
                raise ValueError("Height must be greater than 0")

        params_value: dict[str, Any] = {}
        if fal_aspect_ratio:
            params_value["fal_aspect_ratio"] = fal_aspect_ratio
        if fal_resolution:
            params_value["fal_resolution"] = fal_resolution
        if fal_image_size:
            params_value["fal_image_size"] = fal_image_size
        if openrouter_aspect_ratio or openrouter_image_size:
            params_value["image_config"] = {
                k: v for k, v in [("aspect_ratio", openrouter_aspect_ratio), ("image_size", openrouter_image_size)] if v
            }

        extra = parse_generic_params_json(extra_params)
        for key, val in extra.items():
            if val is not None:
                params_value[key] = val

        if (upscale_choice or "").strip():
            (
                upscale_provider_value,
                upscale_model_value,
                upscale_topaz_model_id_value,
            ) = parse_profile_upscale_choice(session, upscale_choice)
        else:
            # Backward-compatible fallback for older form payloads.
            upscale_provider_value = validate_profile_upscale_provider(upscale_provider)
            upscale_model_value = (
                validate_profile_upscale_model(upscale_model)
                if upscale_provider_value == "local"
                else None
            )
            upscale_topaz_model_id_value = None
        normalized_category_ids = normalize_category_ids(category_ids)
        categories = crud.list_categories_by_ids(session, normalized_category_ids)
        if len(categories) != len(normalized_category_ids):
            raise ValueError("One or more selected categories do not exist")
        crud.create_profile(
            session,
            name=name_value,
            provider=provider_value,
            model=model_value,
            model_config_id=model_cfg_id,
            base_prompt=base_prompt.strip() or None,
            negative_prompt=None,
            width=width_value,
            height=height_value,
            aspect_ratio=None,
            n_images=max(1, n_images),
            seed=parse_optional_int(seed),
            output_format=(output_format.strip().lower() or "png"),
            upscale_provider=upscale_provider_value,
            upscale_model=upscale_model_value,
            upscale_topaz_model_id=upscale_topaz_model_id_value,
            params_json=params_value,
            categories=categories,
            storage_template_id=resolve_default_storage_template_id(session),
        )
    except (ValueError, IntegrityError) as exc:
        return RedirectResponse(url=f"/?workspace_view=profiles&create=1&error={str(exc)}", status_code=303)
    return RedirectResponse(url="/?workspace_view=profiles", status_code=303)


@app.post("/profiles/{profile_id}/update")
def update_profile(
    request: Request,
    profile_id: int,
    name: str = Form(...),
    selected_model_config_id: str = Form(default="", alias="model_config_id"),
    base_prompt: str = Form(default=""),
    width: str = Form(default=""),
    height: str = Form(default=""),
    openrouter_aspect_ratio: str = Form(default=""),
    openrouter_image_size: str = Form(default=""),
    fal_aspect_ratio: str = Form(default=""),
    fal_resolution: str = Form(default=""),
    fal_image_size: str = Form(default=""),
    fal_extra_params: str = Form(default=""),
    extra_params: str = Form(default=""),
    n_images: int = Form(default=1),
    seed: str = Form(default=""),
    output_format: str = Form(default="png"),
    upscale_choice: str = Form(default=""),
    upscale_provider: str = Form(default=""),
    upscale_model: str = Form(default=""),
    category_ids: list[int] = Form(default=[]),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    profile = crud.get_profile(session, profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    try:
        name_value = normalize_profile_name(name)
        model_config_value = parse_optional_int(selected_model_config_id)
        provider_value = getattr(profile, "provider", None)
        model_value = getattr(profile, "model", None)
        model_cfg_id = getattr(profile, "model_config_id", None)
        if model_config_value is not None:
            model_config = crud.get_model_config(session, model_config_value)
            if model_config:
                provider_value = model_config.provider
                model_value = model_config.model
                model_cfg_id = model_config.id

        width_value = parse_optional_int(width)
        height_value = parse_optional_int(height)
        if openrouter_aspect_ratio or openrouter_image_size or provider_value == "openrouter":
            width_value = None
            height_value = None
        else:
            if width_value is not None and width_value <= 0:
                raise ValueError("Width must be greater than 0")
            if height_value is not None and height_value <= 0:
                raise ValueError("Height must be greater than 0")

        params_value = dict(getattr(profile, "params_json", None) or {})
        if fal_aspect_ratio:
            params_value["fal_aspect_ratio"] = fal_aspect_ratio
        elif "fal_aspect_ratio" in params_value and not fal_aspect_ratio:
            params_value.pop("fal_aspect_ratio", None)

        if fal_resolution:
            params_value["fal_resolution"] = fal_resolution
        elif "fal_resolution" in params_value and not fal_resolution:
            params_value.pop("fal_resolution", None)

        if fal_image_size:
            params_value["fal_image_size"] = fal_image_size
        elif "fal_image_size" in params_value and not fal_image_size:
            params_value.pop("fal_image_size", None)

        if openrouter_aspect_ratio or openrouter_image_size:
            params_value["image_config"] = {
                k: v for k, v in [("aspect_ratio", openrouter_aspect_ratio), ("image_size", openrouter_image_size)] if v
            }
        elif "image_config" in params_value and not openrouter_aspect_ratio and not openrouter_image_size:
            params_value.pop("image_config", None)

        extra = parse_generic_params_json(extra_params)
        for key, val in extra.items():
            if val is not None:
                params_value[key] = val

        if (upscale_choice or "").strip():
            (
                upscale_provider_value,
                upscale_model_value,
                upscale_topaz_model_id_value,
            ) = parse_profile_upscale_choice(session, upscale_choice)
        else:
            # Backward-compatible fallback for older form payloads.
            upscale_provider_value = validate_profile_upscale_provider(upscale_provider)
            upscale_model_value = (
                validate_profile_upscale_model(upscale_model)
                if upscale_provider_value == "local"
                else None
            )
            upscale_topaz_model_id_value = None
        normalized_category_ids = normalize_category_ids(category_ids)
        categories = crud.list_categories_by_ids(session, normalized_category_ids)
        if len(categories) != len(normalized_category_ids):
            raise ValueError("One or more selected categories do not exist")
        crud.update_profile(
            session,
            profile,
            name=name_value,
            provider=provider_value,
            model=model_value,
            model_config_id=model_cfg_id,
            base_prompt=base_prompt.strip() or None,
            negative_prompt=None,
            width=width_value,
            height=height_value,
            aspect_ratio=None,
            n_images=max(1, n_images),
            seed=parse_optional_int(seed),
            output_format=(output_format.strip().lower() or "png"),
            upscale_provider=upscale_provider_value,
            upscale_model=upscale_model_value,
            upscale_topaz_model_id=upscale_topaz_model_id_value,
            params_json=params_value,
            categories=categories,
        )
    except (ValueError, IntegrityError) as exc:
        return RedirectResponse(
            url=f"/?workspace_view=profiles&edit_id={profile_id}&error={str(exc)}", status_code=303
        )

    return RedirectResponse(url="/?workspace_view=profiles", status_code=303)


@app.post("/profiles/{profile_id}/delete")
def delete_profile(
    request: Request,
    profile_id: int,
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    profile = crud.get_profile(session, profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")
    try:
        crud.delete_profile(session, profile)
    except IntegrityError:
        return RedirectResponse(
            url="/?workspace_view=profiles&error=Profile cannot be deleted while generations still reference it",
            status_code=303,
        )
    return RedirectResponse(url="/?workspace_view=profiles", status_code=303)


def _parse_gallery_filters(
    profile_name: str | None,
    provider: str | None,
    q: str | None,
    category_ids: list[int],
    min_rating: str | None,
    unrated: bool,
    time_preset: str | None,
    date_from: str | None,
    date_to: str | None,
    thumb_size: str | None,
) -> dict[str, Any]:
    """Parse and normalise gallery filter query parameters.

    Returns a dict with all normalised values and derived fields ready for
    both template rendering and ``gallery_service.list_assets``.
    """
    normalized_category_ids = normalize_category_ids(category_ids)
    parsed_min_rating: int | None = None
    try:
        parsed_min_rating = parse_optional_int(min_rating)
    except ValueError:
        parsed_min_rating = None
    min_rating_value = normalize_min_rating(parsed_min_rating)
    time_preset_value = normalize_time_preset(time_preset)
    parsed_date_from: date | None = None
    parsed_date_to: date | None = None
    try:
        parsed_date_from = parse_optional_date(date_from)
        parsed_date_to = parse_optional_date(date_to)
    except ValueError:
        parsed_date_from = None
        parsed_date_to = None
    if parsed_date_from and parsed_date_to and parsed_date_from > parsed_date_to:
        parsed_date_from, parsed_date_to = parsed_date_to, parsed_date_from
    if parsed_date_from is not None or parsed_date_to is not None:
        time_preset_value = "custom"
    created_after, created_before = build_created_at_bounds(
        time_preset=time_preset_value,
        from_date=parsed_date_from,
        to_date=parsed_date_to,
    )
    thumb_size_value = normalize_thumb_size(thumb_size)

    filter_params: dict[str, Any] = {}
    if profile_name:
        filter_params["profile_name"] = profile_name
    if provider:
        filter_params["provider"] = provider
    if q:
        filter_params["q"] = q
    if normalized_category_ids:
        filter_params["category_ids"] = normalized_category_ids
    if min_rating_value is not None:
        filter_params["min_rating"] = min_rating_value
    if unrated:
        filter_params["unrated"] = "1"
    filter_params["time_preset"] = time_preset_value
    if parsed_date_from is not None:
        filter_params["date_from"] = parsed_date_from.isoformat()
    if parsed_date_to is not None:
        filter_params["date_to"] = parsed_date_to.isoformat()

    gallery_query = urlencode(filter_params, doseq=True)
    return_to_params: dict[str, Any] = {"thumb_size": thumb_size_value}
    return_to_params.update(filter_params)
    return_to = f"/gallery?{urlencode(return_to_params, doseq=True)}"

    return {
        "normalized_category_ids": normalized_category_ids,
        "min_rating_value": min_rating_value,
        "time_preset_value": time_preset_value,
        "parsed_date_from": parsed_date_from,
        "parsed_date_to": parsed_date_to,
        "created_after": created_after,
        "created_before": created_before,
        "thumb_size_value": thumb_size_value,
        "filter_params": filter_params,
        "gallery_query": gallery_query,
        "return_to": return_to,
    }


def _build_asset_detail_template_context(
    request: Request,
    session: Session,
    asset: Asset,
    *,
    return_to: str,
    compact_dialog: bool,
) -> dict[str, Any]:
    """Build a complete template context for rendering asset detail content."""
    profiles = crud.list_profiles(session)
    expand_profiles = list_expand_profiles(profiles)
    session_token = generation_session_token(asset.generation) if asset.generation else ""
    return {
        "request": request,
        "asset": asset,
        "profiles": profiles,
        "expand_profiles": expand_profiles,
        "session_token": session_token,
        "return_to": return_to,
        "asset_meta_pretty": dumps_json(asset.meta_json, pretty=True),
        "profile_snapshot_pretty": (
            dumps_json(asset.generation.profile_snapshot_json, pretty=True)
            if asset.generation
            else "{}"
        ),
        "storage_snapshot_pretty": (
            dumps_json(asset.generation.storage_template_snapshot_json, pretty=True)
            if asset.generation
            else "{}"
        ),
        "request_snapshot_pretty": (
            dumps_json(asset.generation.request_snapshot_json, pretty=True)
            if asset.generation
            else "{}"
        ),
        "compact_dialog": compact_dialog,
    }


@app.get("/gallery", response_class=HTMLResponse)
def gallery_page(
    request: Request,
    page: int = Query(default=1, ge=1),
    asset_id: int | None = Query(default=None),
    profile_name: str | None = Query(default=None),
    provider: str | None = Query(default=None),
    q: str | None = Query(default=None),
    category_ids: list[int] = Query(default=[]),
    min_rating: str | None = Query(default=None),
    unrated: bool = Query(default=False),
    time_preset: str | None = Query(default="today"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    thumb_size: str | None = Query(default="md"),
    message: str | None = Query(default=None),
    error: str | None = Query(default=None),
    session: Session = Depends(get_session),
) -> Any:
    if is_spa_request(request):
        return serve_spa_index()
    if templates is None:
        return spa_fallback_response()

    filters = _parse_gallery_filters(
        profile_name=profile_name,
        provider=provider,
        q=q,
        category_ids=category_ids,
        min_rating=min_rating,
        unrated=unrated,
        time_preset=time_preset,
        date_from=date_from,
        date_to=date_to,
        thumb_size=thumb_size,
    )
    page_data = gallery_service.list_assets(
        session,
        page=page,
        profile_name=profile_name or None,
        provider=provider or None,
        prompt_query=q or None,
        category_ids=filters["normalized_category_ids"] or None,
        min_rating=None if unrated else filters["min_rating_value"],
        unrated_only=unrated,
        created_after=filters["created_after"],
        created_before=filters["created_before"],
    )
    options = gallery_service.list_filter_options(session)

    parsed_date_from = filters["parsed_date_from"]
    parsed_date_to = filters["parsed_date_to"]
    is_htmx_req = is_htmx(request)
    layout = "fragments/base_fragment.html" if is_htmx_req else "layout.html"

    workspace_query = urlencode(filters["filter_params"], doseq=True)
    workspace_return_to = (
        f"/workspace/gallery?{workspace_query}&thumb_size={filters['thumb_size_value']}"
        if workspace_query
        else f"/workspace/gallery?thumb_size={filters['thumb_size_value']}"
    )

    page_return_to = (
        f"/gallery?{workspace_query}&thumb_size={filters['thumb_size_value']}"
        if workspace_query
        else f"/gallery?thumb_size={filters['thumb_size_value']}"
    )

    asset_detail_context: dict[str, Any] | None = None
    if asset_id is not None:
        selected_asset = session.scalar(
            select(Asset)
            .options(selectinload(Asset.generation), selectinload(Asset.categories))
            .where(Asset.id == asset_id)
        )
        if not selected_asset:
            raise HTTPException(status_code=404, detail="Asset not found")
        asset_detail_context = _build_asset_detail_template_context(
            request,
            session,
            selected_asset,
            return_to=workspace_return_to if request.url.path.startswith("/workspace/") or is_htmx_req else page_return_to,
            compact_dialog=False,
        )


    return templates.TemplateResponse(
        request,
        "gallery.html",
        {
            "request": request,
            "page_data": page_data,
            "profile_name": profile_name or "",
            "provider": provider or "",
            "q": q or "",
            "selected_category_ids": filters["normalized_category_ids"],
            "min_rating": filters["min_rating_value"],
            "unrated_only": unrated,
            "time_preset": filters["time_preset_value"],
            "date_from": parsed_date_from.isoformat() if parsed_date_from else "",
            "date_to": parsed_date_to.isoformat() if parsed_date_to else "",
            "thumb_size": filters["thumb_size_value"],
            "gallery_query": filters["gallery_query"],
            "return_to": filters["return_to"],
            "workspace_return_to": workspace_return_to,
            "filter_options": options,
            "message": message or "",
            "error": error or "",
            "hide_header": False,
            "selected_asset": asset_detail_context["asset"] if asset_detail_context else None,
            "asset_detail_context": asset_detail_context,
            "layout_template": layout,
        },
    )


@app.get("/gallery/items", response_class=HTMLResponse)
def gallery_items(
    request: Request,
    page: int = Query(default=2, ge=1),
    profile_name: str | None = Query(default=None),
    provider: str | None = Query(default=None),
    q: str | None = Query(default=None),
    category_ids: list[int] = Query(default=[]),
    min_rating: str | None = Query(default=None),
    unrated: bool = Query(default=False),
    time_preset: str | None = Query(default="today"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    thumb_size: str | None = Query(default="md"),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    filters = _parse_gallery_filters(
        profile_name=profile_name,
        provider=provider,
        q=q,
        category_ids=category_ids,
        min_rating=min_rating,
        unrated=unrated,
        time_preset=time_preset,
        date_from=date_from,
        date_to=date_to,
        thumb_size=thumb_size,
    )
    page_data = gallery_service.list_assets(
        session,
        page=page,
        profile_name=profile_name or None,
        provider=provider or None,
        prompt_query=q or None,
        category_ids=filters["normalized_category_ids"] or None,
        min_rating=None if unrated else filters["min_rating_value"],
        unrated_only=unrated,
        created_after=filters["created_after"],
        created_before=filters["created_before"],
    )

    return templates.TemplateResponse(
        request,
        "fragments/gallery_items.html",
        {
            "request": request,
            "page_data": page_data,
            "thumb_size": filters["thumb_size_value"],
            "gallery_query": filters["gallery_query"],
            "return_to": filters["return_to"],
        },
    )


@app.post("/assets/{asset_id}/rating")
def update_asset_rating(
    request: Request,
    asset_id: int,
    rating: int = Form(...),
    return_to: str = Form(default="/gallery"),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    if rating < 0 or rating > 5:
        return gallery_redirect(return_to, error="Rating must be between 0 and 5")

    asset = crud.get_asset(session, asset_id, with_generation=False)
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")

    asset.rating = None if rating == 0 else rating
    session.add(asset)
    session.commit()
    if rating == 0:
        return gallery_redirect(return_to, message="Rating removed")
    return gallery_redirect(return_to, message="Rating updated")


@app.post("/assets/bulk-set-categories")
def bulk_set_asset_categories(
    request: Request,
    asset_ids: list[int] = Form(default=[]),
    category_ids: list[int] = Form(default=[]),
    return_to: str = Form(default="/gallery"),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    requested_asset_ids = sorted({item for item in asset_ids if item > 0})
    if not requested_asset_ids:
        return gallery_redirect(return_to, error="No assets selected")

    normalized_category_ids = normalize_category_ids(category_ids)
    if not normalized_category_ids:
        return gallery_redirect(return_to, error="Select at least one category")

    categories = crud.list_categories_by_ids(session, normalized_category_ids)
    if len(categories) != len(normalized_category_ids):
        return gallery_redirect(return_to, error="One or more categories do not exist")

    assets = list(
        session.scalars(
            select(Asset)
            .options(selectinload(Asset.categories))
            .where(Asset.id.in_(requested_asset_ids))
        ).all()
    )
    by_id = {asset.id: asset for asset in assets}

    updated = 0
    missing = 0
    for asset_id in requested_asset_ids:
        asset = by_id.get(asset_id)
        if not asset:
            missing += 1
            continue
        asset.categories = list(categories)
        session.add(asset)
        updated += 1

    if updated:
        session.commit()

    message = None
    error = None
    if updated:
        message = (
            f"Updated categories for {updated} asset(s) "
            f"({len(normalized_category_ids)} categories)"
        )
    if missing:
        error = f"{missing} asset(s) not found"
    if not updated and not missing:
        error = "No assets updated"

    return gallery_redirect(return_to, message=message, error=error)


@app.post("/assets/bulk-delete")
def bulk_delete_assets(
    request: Request,
    asset_ids: list[int] = Form(default=[]),
    return_to: str = Form(default="/gallery"),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
) -> RedirectResponse:
    validate_csrf_or_raise(request, csrf_token)
    if not asset_ids:
        return gallery_redirect(return_to, error="No assets selected")

    deleted = 0
    failures = 0

    for asset_id in asset_ids:
        if generation_service.delete_asset(session, asset_id):
            deleted += 1
        else:
            failures += 1

    message = None
    error = None
    if deleted:
        message = f"Deleted {deleted} asset(s)"
    if failures:
        error = f"{failures} asset(s) could not be deleted"
    if not deleted and not failures:
        error = "No assets deleted"

    return gallery_redirect(return_to, message=message, error=error)


@app.get("/assets/{asset_id}", response_class=HTMLResponse)
def asset_detail(
    request: Request,
    asset_id: int,
    return_to: str | None = Query(default="/gallery"),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    htmx_request = is_htmx(request)
    asset = session.scalar(
        select(Asset)
        .options(selectinload(Asset.generation), selectinload(Asset.categories))
        .where(Asset.id == asset_id)
    )
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")

    resolved_return_to = safe_gallery_return_to(return_to)
    context = _build_asset_detail_template_context(
        request,
        session,
        asset,
        return_to=resolved_return_to,
        compact_dialog=htmx_request,
    )
    template_name = (
        "fragments/asset_detail_dialog_body.html"
        if htmx_request
        else "asset_detail.html"
    )
    return templates.TemplateResponse(request, template_name, context)


@app.post("/assets/{asset_id}/delete")
def delete_asset(
    request: Request,
    asset_id: int,
    return_to: str = Form(default="/gallery"),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
):
    validate_csrf_or_raise(request, csrf_token)
    deleted = generation_service.delete_asset(session, asset_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Asset not found")
    if is_htmx(request):
        return templates.TemplateResponse(
            request,
            "fragments/flash.html",
            {"request": request, "message": "Asset deleted"},
        )
    return RedirectResponse(url=safe_gallery_return_to(return_to), status_code=303)


@app.post("/generations/{generation_id}/delete")
def delete_generation(
    request: Request,
    generation_id: int,
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
):
    validate_csrf_or_raise(request, csrf_token)
    deleted = generation_service.delete_generation(session, generation_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Generation not found")
    if is_htmx(request):
        return templates.TemplateResponse(
            request,
            "fragments/flash.html",
            {"request": request, "message": "Generation deleted"},
        )
    return RedirectResponse(url="/gallery", status_code=303)


@app.post("/generations/{generation_id}/chat-delete")
def chat_delete_generation(
    request: Request,
    generation_id: int,
    active_conversation: str = Form(default=""),
    workspace_view: str = Form(default="chat"),
    artbook_filter: str = Form(default="all"),
    artbook_name_query: str = Form(default=""),
    csrf_token: str = Form(...),
    session: Session = Depends(get_session),
):
    """Mark a single generation as deleted from the chat/artbook workspace (soft-delete)."""
    validate_csrf_or_raise(request, csrf_token)
    generation = crud.get_generation(session, generation_id)
    if not generation:
        raise HTTPException(status_code=404, detail="Generation not found")

    snapshot = dict(generation.request_snapshot_json or {})
    snapshot["chat_deleted"] = True
    generation.request_snapshot_json = snapshot
    session.add(generation)
    session.commit()

    if is_htmx(request):
        return Response(status_code=200)

    return generate_workspace_redirect(
        conversation=active_conversation or "new",
        workspace_view=workspace_view,
        extra_params={
            "artbook_filter": normalize_artbook_filter(artbook_filter),
            "artbook_name_query": normalize_artbook_name_query(artbook_name_query),
        },
    )


def _create_generation_for_retry(
    session: Session,
    source: Generation,
    profile_id: int | None,
    model_config_id: int | None = None,
) -> Generation:
    """Create a new queued generation for a retry request.

    If *profile_id* refers to an existing profile, the generation is built
    from that profile using the original prompt and any chat session context
    from *source*.  Otherwise falls back to cloning the source generation's
    own snapshot data.
    """
    if profile_id is not None:
        profile = crud.get_profile(session, profile_id)
        if profile is not None:
            request_snapshot = source.request_snapshot_json or {}
            overrides: dict[str, Any] = {}
            chat_session_id = request_snapshot.get("chat_session_id")
            if chat_session_id:
                overrides["chat_session_id"] = chat_session_id
            if model_config_id is not None:
                model_cfg = crud.get_model_config(session, model_config_id)
                if model_cfg:
                    overrides["model_config_id"] = model_cfg.id
                    overrides["provider"] = model_cfg.provider
                    overrides["model"] = model_cfg.model
            return generation_service.create_generation_from_profile(
                session, profile, source.prompt_user, overrides=overrides
            )
    return generation_service.create_generation_from_snapshot(session, source)


@app.post("/generations/{generation_id}/rerun", response_class=HTMLResponse)
def rerun_generation(
    request: Request,
    generation_id: int,
    background_tasks: BackgroundTasks,
    view: str = Query(default="default"),
    csrf_token: str = Form(...),
    profile_id: int | None = Form(default=None),
    model_config_id: int | None = Form(default=None),
    session: Session = Depends(get_session),
) -> HTMLResponse:
    validate_csrf_or_raise(request, csrf_token)
    source = crud.get_generation(session, generation_id)
    if not source:
        raise HTTPException(status_code=404, detail="Generation not found")

    generation = _create_generation_for_retry(session, source, profile_id, model_config_id)
    generation_service.enqueue(background_tasks, generation.id)

    # Update session preferences if we have a chat session
    request_snapshot = source.request_snapshot_json or {}
    chat_session_id = request_snapshot.get("chat_session_id")
    if chat_session_id:
        crud.upsert_chat_session_preferences(
            session,
            chat_session_id=chat_session_id,
            last_profile_id=profile_id,
            last_model_config_id=model_config_id,
        )

    template_name = (
        "fragments/chat_generation_item.html"
        if view.strip().lower() == "chat"
        else "fragments/job_status.html"
    )
    return templates.TemplateResponse(
        request,
        template_name,
        {
            "request": request,
            "generation": generation,
            "assets": [],
        },
    )


@app.get("/assets/{asset_id}/file")
def asset_file(asset_id: int, session: Session = Depends(get_session)) -> FileResponse:
    asset = session.scalar(
        select(Asset)
        .options(selectinload(Asset.generation))
        .where(Asset.id == asset_id)
    )
    if not asset or not asset.generation:
        raise HTTPException(status_code=404, detail="Asset not found")
    absolute_path = generation_service.asset_absolute_path(asset, which="file")
    if not absolute_path.exists():
        raise HTTPException(status_code=404, detail="Asset file missing")
    return FileResponse(path=absolute_path, media_type=asset.mime)


@app.get("/assets/{asset_id}/download")
def asset_download(
    asset_id: int, session: Session = Depends(get_session)
) -> FileResponse:
    asset = session.scalar(
        select(Asset)
        .options(selectinload(Asset.generation))
        .where(Asset.id == asset_id)
    )
    if not asset or not asset.generation:
        raise HTTPException(status_code=404, detail="Asset not found")
    absolute_path = generation_service.asset_absolute_path(asset, which="file")
    if not absolute_path.exists():
        raise HTTPException(status_code=404, detail="Asset file missing")
    filename = Path(asset.file_path).name
    return FileResponse(path=absolute_path, media_type=asset.mime, filename=filename)


@app.get("/assets/{asset_id}/thumb")
def asset_thumbnail(
    asset_id: int, session: Session = Depends(get_session)
) -> FileResponse:
    asset = session.scalar(
        select(Asset)
        .options(selectinload(Asset.generation))
        .where(Asset.id == asset_id)
    )
    if not asset or not asset.generation:
        raise HTTPException(status_code=404, detail="Asset not found")
    absolute_path = generation_service.asset_absolute_path(asset, which="thumb")
    if not absolute_path.exists():
        try:
            original_path = generation_service.asset_absolute_path(asset, which="file")
            if original_path.exists():
                base_dir = generation_service._base_dir_from_snapshot(
                    asset.generation.storage_template_snapshot_json
                )
                thumbnail_service.create_thumbnail(base_dir, asset.file_path)
                if absolute_path.exists():
                    thumb_media = "image/svg+xml" if absolute_path.suffix.lower() == ".svg" else "image/webp"
                    return FileResponse(
                        path=absolute_path,
                        media_type=thumb_media,
                        headers={"Cache-Control": "public, max-age=604800, immutable"},
                    )
        except Exception as exc:
            logger.error(f"Failed to automatically generate missing asset thumbnail: {exc}")
        raise HTTPException(status_code=404, detail="Thumbnail missing")
    thumb_media = "image/svg+xml" if absolute_path.suffix.lower() == ".svg" else "image/webp"
    return FileResponse(
        path=absolute_path,
        media_type=thumb_media,
        headers={"Cache-Control": "public, max-age=604800, immutable"},
    )


@app.get("/generations/{generation_id}/input-images/{image_index}")
def generation_input_image_thumbnail(
    generation_id: int,
    image_index: int,
    session: Session = Depends(get_session),
) -> Response:
    generation = session.scalar(
        select(Generation).where(Generation.id == generation_id)
    )
    if not generation:
        raise HTTPException(status_code=404, detail="Generation not found")

    snapshot = generation.request_snapshot_json or {}
    input_images = snapshot.get("input_images")
    if not isinstance(input_images, list):
        raise HTTPException(status_code=404, detail="Input image not found")
    if image_index < 0 or image_index >= len(input_images):
        raise HTTPException(status_code=404, detail="Input image not found")

    item = input_images[image_index]
    if not isinstance(item, dict):
        raise HTTPException(status_code=404, detail="Input image not found")

    b64_value = item.get("b64")
    if not isinstance(b64_value, str) or not b64_value.strip():
        raise HTTPException(status_code=404, detail="Input image not available")

    try:
        image_bytes = base64.b64decode(b64_value)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid input image data") from exc

    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            img = img.convert("RGB")
            thumb_max_px = settings.thumb_max_px if hasattr(settings, "thumb_max_px") else 384
            img.thumbnail((thumb_max_px, thumb_max_px))
            buffer = io.BytesIO()
            img.save(buffer, format="WEBP", quality=85)
            thumb_bytes = buffer.getvalue()
        return Response(content=thumb_bytes, media_type="image/webp")
    except Exception as exc:
        logger.error(f"Failed to generate thumbnail for input image: {exc}")
        media_type = str(item.get("mime") or "image/png").strip() or "image/png"
        return Response(content=image_bytes, media_type=media_type)


if __name__ == "__main__":
    from app.cli import start

    start()
