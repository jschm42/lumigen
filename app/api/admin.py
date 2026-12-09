"""Admin REST API routes."""
from __future__ import annotations

import io
import json
import shutil
import sys
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse, Response
from PIL import Image, ImageOps
from sqlalchemy.orm import Session

from app.api.deps import raise_http, require_admin, user_service
from app.config import get_settings
from app.db import crud
from app.db.engine import get_session
from app.db.models import User
from app.providers.base import ENDPOINT_PROVIDERS, EndpointConfig, ProviderError
from app.providers.comfyui_workflow import PLACEHOLDERS, WorkflowError, parse_workflow
from app.providers.fal_upscale_adapter import FalUpscaleService
from app.services.app_settings_service import AppSettingsService
from app.services.import_export_service import (
    export_all,
    export_styles,
    export_styles_zip,
    import_models,
    import_profiles,
    import_styles,
    import_styles_zip,
    validate_import_payload,
)
from app.services.model_config_service import ModelConfigService
from app.services.style_service import restore_default_styles
from app.services.user_service import UserServiceError
from app.utils.paths import ensure_dir

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])
settings = get_settings()
app_settings_service = AppSettingsService()
model_config_service = ModelConfigService(settings)
fal_upscale_service = FalUpscaleService()


@router.get("/providers")
def get_providers(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
    """List provider API key statuses including the media kinds each provider supports."""
    from app.api.generation import provider_registry

    keys = crud.list_provider_api_keys(session)
    key_map = {k.provider.lower(): k for k in keys}
    media_types_by_provider = provider_registry.provider_media_types()
    result = []
    for provider, meta in _provider_catalog():
        media_types = media_types_by_provider.get(provider, ["image"])
        result.append({
            "provider": provider,
            "display_name": meta["display_name"],
            "homepage_url": meta["homepage_url"],
            "has_key": provider in key_map or model_config_service.has_env_api_key(provider),
            "media_types": media_types,
            "supports_video": "video" in media_types,
        })
    return result


def _provider_catalog() -> list[tuple[str, dict[str, str]]]:
    """Return all user-facing providers (registry order by display name, stub excluded)."""
    from app.api.generation import provider_registry

    meta = provider_registry.provider_meta()
    # Endpoint-based providers have no global key; they are configured under Admin -> Endpoints.
    items = [(name, info) for name, info in meta.items() if name != "stub" and name not in ENDPOINT_PROVIDERS]
    return sorted(items, key=lambda item: (item[1]["display_name"] or item[0]).lower())


def _parse_price(payload: dict[str, Any], key: str, current: float | None) -> float | None:
    """Read an optional non-negative price from *payload*; empty values clear the price."""
    if key not in payload:
        return current
    raw = payload.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"{key} must be a number.") from exc
    if value < 0 or value != value:
        raise HTTPException(status_code=400, detail=f"{key} must not be negative.")
    return value


def _serialize_model_config(c: Any) -> dict[str, Any]:
    """Serialize a model configuration including its optional prices."""
    from app.api.generation import provider_registry

    media_type = provider_registry.media_type_for(c.provider, c.model)
    is_video = media_type == "video"
    explicit_image_input = getattr(c, "supports_image_input", None)
    return {
        "id": c.id,
        "name": c.name,
        "provider": c.provider,
        "model_identifier": c.model,
        "media_type": media_type,
        "capabilities": provider_registry.capabilities_for(c.provider, c.model, explicit_image_input),
        # Explicit admin override (None = auto-detect) and the effective value.
        "supports_image_input": explicit_image_input,
        "image_input": provider_registry.supports_image_input(c.provider, c.model, explicit_image_input),
        "is_active": True,
        "is_default": False,
        "supported_aspect_ratios": ["1:1", "16:9", "9:16", "4:3", "3:4", "21:9"],
        "supported_resolutions": ["720p", "1080p"] if is_video else ["0.5K", "1K", "2K", "4K"],
        "price_input_per_mtok": c.price_input_per_mtok,
        "price_output_per_mtok": c.price_output_per_mtok,
        "price_per_image": c.price_per_image,
        "endpoint_id": c.endpoint_id,
        "endpoint_name": c.endpoint.name if c.endpoint_id and c.endpoint else None,
        "provider_options": c.provider_options or {},
    }


_PRICE_FIELDS = ("price_input_per_mtok", "price_output_per_mtok", "price_per_image")


def _parse_image_input(payload: dict[str, Any], current: bool | None) -> bool | None:
    """Read the optional image-input override; ``None``/``"auto"`` means auto-detect."""
    if "supports_image_input" not in payload:
        return current
    raw = payload.get("supports_image_input")
    if raw is None or raw == "" or raw == "auto":
        return None
    if isinstance(raw, bool):
        return raw
    raise HTTPException(status_code=400, detail="supports_image_input must be true, false or null.")


@router.post("/providers/{provider}")
def update_provider_key(
    provider: str,
    payload: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Set or update provider API key."""
    api_key = (payload.get("api_key") or "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="API key is required")

    provider_name = provider.strip().lower()
    try:
        encrypted = model_config_service.encrypt_api_key(api_key)
        crud.upsert_provider_api_key(session, provider=provider_name, api_key_encrypted=encrypted)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True}


@router.delete("/providers/{provider}")
def delete_provider_key(
    provider: str,
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    """Delete provider API key."""
    crud.delete_provider_api_key(session, provider.strip().lower())
    return {"success": True}


@router.post("/providers/{provider}/test")
async def test_provider_connection(
    provider: str,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Test API connection to provider."""
    provider_name = provider.strip().lower()
    has_key = (
        crud.get_provider_api_key(session, provider_name) is not None
        or model_config_service.has_env_api_key(provider_name)
    )
    if not has_key:
        raise HTTPException(
            status_code=400, detail=f"No API key configured for {provider.upper()}."
        )
    return {"success": True, "message": f"Connection to {provider.upper()} tested successfully."}


_ANTHROPIC_CURATED_MODELS = [
    "claude-sonnet-4-20250514",
    "claude-3-7-sonnet-20250219",
    "claude-3-5-sonnet-20241022",
    "claude-3-5-haiku-20241022",
]


async def _discover_anthropic_models(api_key: str | None) -> list[str]:
    """Query Anthropic's models API when an API key is available, else return curated defaults."""
    if not api_key:
        return list(_ANTHROPIC_CURATED_MODELS)

    import httpx

    timeout = httpx.Timeout(
        settings.llm_models_timeout_seconds,
        connect=settings.llm_models_connect_timeout_seconds,
    )
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.get(
            "https://api.anthropic.com/v1/models",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
        )
    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"Anthropic models request failed ({response.status_code}).",
        )
    body = response.json()
    models = [
        str(item["id"]).strip()
        for item in (body.get("data") or [])
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
    ]
    return sorted(set(models)) or list(_ANTHROPIC_CURATED_MODELS)


@router.get("/providers/{provider}/discover-models")
async def discover_provider_models(
    provider: str,
    purpose: str = "image",
    reasoning_model_id: int | None = None,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Discover available models from *provider* using live APIs where supported."""
    _ = session
    from app.api.generation import provider_registry
    from app.providers.base import ProviderConfigError, ProviderError

    provider_name = provider.strip().lower()
    normalized_purpose = purpose.strip().lower()
    if normalized_purpose not in {"image", "reasoning"}:
        raise HTTPException(status_code=400, detail="purpose must be 'image' or 'reasoning'.")

    api_key = model_config_service.get_default_api_key(provider_name)
    if reasoning_model_id is not None:
        custom_key = model_config_service.get_reasoning_model_api_key(reasoning_model_id)
        if custom_key:
            api_key = custom_key

    if provider_name == "anthropic" and normalized_purpose == "reasoning":
        models = await _discover_anthropic_models(api_key)
        return {
            "models": models,
            "count": len(models),
            "media_types": {},
            "video_models": [],
        }

    try:
        if normalized_purpose == "reasoning":
            models = await provider_registry.list_reasoning_models(provider_name, api_key=api_key)
        else:
            models = await provider_registry.list_models(provider_name, api_key=api_key)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Unknown provider: {provider_name}") from exc
    except ProviderConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except (httpx.TimeoutException, httpx.RequestError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"{provider_name.upper()} models request failed: {exc}",
        ) from exc

    # Annotate every discovered model with the media type it produces so the admin
    # UI can distinguish image from video models (e.g. FAL.ai video models).
    media_types = (
        {model: provider_registry.media_type_for(provider_name, model) for model in models}
        if normalized_purpose == "image"
        else {}
    )
    return {
        "models": models,
        "count": len(models),
        "media_types": media_types,
        "video_models": [model for model, kind in media_types.items() if kind == "video"],
    }


@router.get("/models")
def list_admin_models(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
    """List all model configurations."""
    return [_serialize_model_config(c) for c in crud.list_model_configs(session)]


@router.post("/models")
def create_model_config(
    payload: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Create a new model configuration."""
    name = payload.get("name", "").strip()
    model = payload.get("model_identifier", "").strip()
    provider = payload.get("provider", "openrouter").strip()

    if not name or not model:
        raise HTTPException(status_code=400, detail="Name and model identifier required")

    endpoint_id, provider_options = _resolve_model_endpoint(session, provider, payload, None, None)
    cfg = crud.create_model_config(
        session,
        name=name,
        provider=provider,
        model=model,
        endpoint_id=endpoint_id,
        provider_options=provider_options,
        supports_image_input=_parse_image_input(payload, None),
        **{key: _parse_price(payload, key, None) for key in _PRICE_FIELDS},
    )
    return _serialize_model_config(cfg)


@router.put("/models/{model_id}")
def update_model_config(
    model_id: int,
    payload: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Update a model configuration."""
    cfg = crud.get_model_config(session, model_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="Model config not found")

    provider = str(payload.get("provider", cfg.provider) or "").strip()
    endpoint_id, provider_options = _resolve_model_endpoint(
        session, provider, payload, cfg.endpoint_id, cfg.provider_options
    )
    cfg = crud.update_model_config(
        session,
        cfg,
        name=payload.get("name", cfg.name),
        provider=provider,
        model=payload.get("model_identifier", cfg.model),
        endpoint_id=endpoint_id,
        provider_options=provider_options,
        supports_image_input=_parse_image_input(payload, cfg.supports_image_input),
        **{key: _parse_price(payload, key, getattr(cfg, key)) for key in _PRICE_FIELDS},
    )
    return _serialize_model_config(cfg)


def _resolve_model_endpoint(
    session: Session,
    provider: str,
    payload: dict[str, Any],
    current_endpoint_id: int | None,
    current_options: dict[str, Any] | None,
) -> tuple[int | None, dict[str, Any] | None]:
    """Validate the endpoint link and adapter options of a model config payload.

    Built-in providers never carry an endpoint. Endpoint-based providers
    (OpenAI-compatible, ComfyUI) require an endpoint of the same kind; a ComfyUI
    ``workflow`` option is validated as an API-format graph.
    """
    if provider not in ENDPOINT_PROVIDERS:
        return None, None

    raw_id = payload.get("endpoint_id", current_endpoint_id)
    try:
        endpoint_id = int(raw_id) if raw_id not in (None, "") else None
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="endpoint_id must be a number.") from exc
    if endpoint_id is None:
        raise HTTPException(status_code=400, detail="Select the endpoint this model runs on.")
    endpoint = crud.get_custom_endpoint(session, endpoint_id)
    if endpoint is None:
        raise HTTPException(status_code=400, detail="The selected endpoint does not exist.")
    if endpoint.kind != provider:
        raise HTTPException(status_code=400, detail=f"Endpoint {endpoint.name!r} is not a {provider} endpoint.")

    options = payload.get("provider_options", current_options)
    if options in (None, ""):
        return endpoint_id, None
    if not isinstance(options, dict):
        raise HTTPException(status_code=400, detail="provider_options must be an object.")
    # Keep "" values: e.g. response_format="" means "omit the field" for OpenAI-compatible servers.
    options = {key: value for key, value in options.items() if value is not None}
    if provider == "comfyui" and "workflow" in options:
        try:
            options["workflow"] = parse_workflow(options["workflow"])
        except WorkflowError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid ComfyUI workflow: {exc}") from exc
    return endpoint_id, options or None


@router.delete("/models/{model_id}")
def delete_model_config(
    model_id: int,
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    """Delete a model configuration."""
    cfg = crud.get_model_config(session, model_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="Model config not found")

    crud.delete_model_config(session, cfg)
    return {"success": True}


_ENDPOINT_KIND_LABELS = {"openai_compatible": "OpenAI-compatible API", "comfyui": "ComfyUI"}


def _serialize_endpoint(endpoint: Any, model_count: int = 0) -> dict[str, Any]:
    """Serialize a custom endpoint without exposing its API key."""
    return {
        "id": endpoint.id,
        "name": endpoint.name,
        "kind": endpoint.kind,
        "kind_label": _ENDPOINT_KIND_LABELS.get(endpoint.kind, endpoint.kind),
        "base_url": endpoint.base_url,
        "has_api_key": bool(endpoint.api_key_encrypted),
        "is_active": bool(endpoint.is_active),
        "model_count": model_count,
    }


def _normalize_base_url(value: Any) -> str:
    """Return a trimmed http(s) base URL without trailing slash or raise HTTP 400."""
    url = str(value or "").strip().rstrip("/")
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Base URL must start with http:// or https://.")
    if len(url) > 512:
        raise HTTPException(status_code=400, detail="Base URL is too long.")
    return url


def _normalize_kind(value: Any) -> str:
    """Return a supported endpoint kind or raise HTTP 400."""
    kind = str(value or "").strip().lower()
    if kind not in ENDPOINT_PROVIDERS:
        raise HTTPException(
            status_code=400, detail=f"Endpoint type must be one of: {', '.join(ENDPOINT_PROVIDERS)}."
        )
    return kind


def _encrypt_optional_key(payload: dict[str, Any], current: str | None) -> str | None:
    """Return the encrypted key for a payload: new key, cleared key or the unchanged current one."""
    if payload.get("clear_api_key"):
        return None
    api_key = str(payload.get("api_key") or "").strip()
    if not api_key:
        return current
    try:
        return model_config_service.encrypt_api_key(api_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _validated_name(value: Any) -> str:
    """Return a trimmed endpoint name or raise HTTP 400."""
    name = str(value or "").strip()
    if not name or len(name) > 80:
        raise HTTPException(status_code=400, detail="Name is required (max. 80 characters).")
    return name


@router.get("/endpoints")
def list_endpoints(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
    """List custom endpoints (OpenAI-compatible APIs and ComfyUI servers) with model counts."""
    return [
        _serialize_endpoint(e, len(crud.list_model_configs_for_endpoint(session, e.id)))
        for e in crud.list_custom_endpoints(session)
    ]


@router.get("/endpoints/meta")
def endpoint_meta() -> dict[str, Any]:
    """Return endpoint types and the ComfyUI workflow placeholders for the admin editor."""
    return {
        "kinds": [{"value": kind, "label": label} for kind, label in _ENDPOINT_KIND_LABELS.items()],
        "comfyui_placeholders": list(PLACEHOLDERS),
    }


@router.post("/endpoints")
def create_endpoint(payload: dict[str, Any], session: Session = Depends(get_session)) -> dict[str, Any]:
    """Create a custom endpoint; the API key is optional and stored encrypted."""
    name = _validated_name(payload.get("name"))
    if crud.get_custom_endpoint_by_name(session, name):
        raise HTTPException(status_code=409, detail=f"An endpoint named {name!r} already exists.")
    endpoint = crud.create_custom_endpoint(
        session,
        name=name,
        kind=_normalize_kind(payload.get("kind")),
        base_url=_normalize_base_url(payload.get("base_url")),
        api_key_encrypted=_encrypt_optional_key(payload, None),
        is_active=bool(payload.get("is_active", True)),
    )
    return _serialize_endpoint(endpoint)


@router.put("/endpoints/{endpoint_id}")
def update_endpoint(
    endpoint_id: int, payload: dict[str, Any], session: Session = Depends(get_session)
) -> dict[str, Any]:
    """Update a custom endpoint. Omit ``api_key`` to keep the stored key; ``clear_api_key`` removes it."""
    endpoint = crud.get_custom_endpoint(session, endpoint_id)
    if endpoint is None:
        raise HTTPException(status_code=404, detail="Endpoint not found")
    name = _validated_name(payload.get("name", endpoint.name))
    duplicate = crud.get_custom_endpoint_by_name(session, name)
    if duplicate and duplicate.id != endpoint.id:
        raise HTTPException(status_code=409, detail=f"An endpoint named {name!r} already exists.")
    models = crud.list_model_configs_for_endpoint(session, endpoint.id)
    kind = _normalize_kind(payload.get("kind", endpoint.kind))
    if kind != endpoint.kind and models:
        raise HTTPException(status_code=409, detail="The type cannot change while models use this endpoint.")
    endpoint = crud.update_custom_endpoint(
        session,
        endpoint,
        name=name,
        kind=kind,
        base_url=_normalize_base_url(payload.get("base_url", endpoint.base_url)),
        api_key_encrypted=_encrypt_optional_key(payload, endpoint.api_key_encrypted),
        is_active=bool(payload.get("is_active", endpoint.is_active)),
    )
    return _serialize_endpoint(endpoint, len(models))


@router.delete("/endpoints/{endpoint_id}")
def delete_endpoint(endpoint_id: int, session: Session = Depends(get_session)) -> dict[str, bool]:
    """Delete a custom endpoint; refused (409) while model configurations still use it."""
    endpoint = crud.get_custom_endpoint(session, endpoint_id)
    if endpoint is None:
        raise HTTPException(status_code=404, detail="Endpoint not found")
    models = crud.list_model_configs_for_endpoint(session, endpoint.id)
    if models:
        names = ", ".join(m.name for m in models)
        raise HTTPException(
            status_code=409, detail=f"Endpoint is used by model(s): {names}. Delete or move them first."
        )
    crud.delete_custom_endpoint(session, endpoint)
    return {"success": True}


@router.post("/endpoints/test")
async def test_endpoint(payload: dict[str, Any], session: Session = Depends(get_session)) -> dict[str, Any]:
    """Check connectivity by listing models; works for unsaved settings (``id`` reuses the stored key)."""
    from app.api.generation import provider_registry

    kind = _normalize_kind(payload.get("kind"))
    base_url = _normalize_base_url(payload.get("base_url"))
    api_key = str(payload.get("api_key") or "").strip() or None
    stored = crud.get_custom_endpoint(session, int(payload["id"])) if payload.get("id") else None
    if api_key is None and stored is not None and stored.api_key_encrypted and not payload.get("clear_api_key"):
        api_key = model_config_service.decrypt_api_key(stored.api_key_encrypted)
    config = EndpointConfig(
        id=stored.id if stored else 0, name="connection test", kind=kind, base_url=base_url, api_key=api_key
    )
    try:
        models = await provider_registry.list_endpoint_models(config)
    except ProviderError as exc:
        return {"success": False, "message": str(exc), "models": []}
    noun = "checkpoint" if kind == "comfyui" else "model"
    plural = "" if len(models) == 1 else "s"
    return {"success": True, "message": f"Connected. {len(models)} {noun}{plural} available.", "models": models}


@router.get("/endpoints/{endpoint_id}/models")
async def list_endpoint_models(endpoint_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    """Discover the models (or ComfyUI checkpoints) offered by a saved endpoint."""
    from app.api.generation import provider_registry

    endpoint = crud.get_custom_endpoint(session, endpoint_id)
    if endpoint is None:
        raise HTTPException(status_code=404, detail="Endpoint not found")
    try:
        models = await provider_registry.list_endpoint_models(
            model_config_service.endpoint_config_from_row(endpoint)
        )
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"models": models}


def _serialize_reasoning_model_config(c: Any) -> dict[str, Any]:
    """Serialize a reasoning model configuration."""
    return {
        "id": c.id,
        "name": c.name,
        "provider": c.provider,
        "model_identifier": c.model,
        "description": c.description or "",
        "use_custom_api_key": bool(c.use_custom_api_key),
        "has_custom_api_key": bool(c.api_key_encrypted),
        "is_default": bool(c.is_default),
        "is_active": bool(c.is_active),
        "price_input_per_mtok": c.price_input_per_mtok,
        "price_output_per_mtok": c.price_output_per_mtok,
    }


@router.get("/reasoning-models")
def list_admin_reasoning_models(
    session: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    """List all reasoning model configurations."""
    return [_serialize_reasoning_model_config(c) for c in crud.list_reasoning_model_configs(session)]


@router.post("/reasoning-models")
def create_reasoning_model(
    payload: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Create a new reasoning model configuration."""
    name = str(payload.get("name", "")).strip()
    model = str(payload.get("model_identifier", "")).strip()
    provider = str(payload.get("provider", "openrouter")).strip().lower()

    if not name or not model:
        raise HTTPException(status_code=400, detail="Name and model identifier required")

    use_custom_key = bool(payload.get("use_custom_api_key"))
    api_key_encrypted = None
    custom_key = str(payload.get("custom_api_key", "")).strip()
    if use_custom_key and custom_key:
        api_key_encrypted = model_config_service.encrypt_api_key(custom_key)

    cfg = crud.create_reasoning_model_config(
        session,
        name=name,
        provider=provider,
        model=model,
        description=str(payload.get("description", "")).strip() or None,
        use_custom_api_key=use_custom_key,
        api_key_encrypted=api_key_encrypted,
        is_default=bool(payload.get("is_default", False)),
        is_active=bool(payload.get("is_active", True)),
        price_input_per_mtok=_parse_price(payload, "price_input_per_mtok", None),
        price_output_per_mtok=_parse_price(payload, "price_output_per_mtok", None),
    )
    return _serialize_reasoning_model_config(cfg)


@router.put("/reasoning-models/{model_id}")
def update_reasoning_model(
    model_id: int,
    payload: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Update a reasoning model configuration."""
    cfg = crud.get_reasoning_model_config(session, model_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="Reasoning model not found")

    use_custom_key = bool(payload.get("use_custom_api_key", cfg.use_custom_api_key))
    api_key_encrypted = cfg.api_key_encrypted
    custom_key = payload.get("custom_api_key")
    if custom_key is not None:
        key_str = str(custom_key).strip()
        if key_str:
            api_key_encrypted = model_config_service.encrypt_api_key(key_str)
        elif not use_custom_key:
            api_key_encrypted = None

    fields: dict[str, Any] = {
        "name": payload.get("name", cfg.name),
        "provider": payload.get("provider", cfg.provider),
        "model": payload.get("model_identifier", cfg.model),
        "description": payload.get("description", cfg.description),
        "use_custom_api_key": use_custom_key,
        "api_key_encrypted": api_key_encrypted,
        "is_default": payload.get("is_default", cfg.is_default),
        "is_active": payload.get("is_active", cfg.is_active),
        "price_input_per_mtok": _parse_price(payload, "price_input_per_mtok", cfg.price_input_per_mtok),
        "price_output_per_mtok": _parse_price(payload, "price_output_per_mtok", cfg.price_output_per_mtok),
    }

    cfg = crud.update_reasoning_model_config(session, cfg, **fields)
    return _serialize_reasoning_model_config(cfg)


@router.delete("/reasoning-models/{model_id}")
def delete_reasoning_model(
    model_id: int,
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    """Delete a reasoning model configuration."""
    cfg = crud.get_reasoning_model_config(session, model_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="Reasoning model not found")
    crud.delete_reasoning_model_config(session, cfg)
    return {"success": True}


@router.post("/reasoning-models/{model_id}/set-default")
def set_default_reasoning_model(
    model_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Designate a reasoning model configuration as the system default."""
    cfg = crud.get_reasoning_model_config(session, model_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="Reasoning model not found")
    cfg = crud.update_reasoning_model_config(session, cfg, is_default=True)
    return _serialize_reasoning_model_config(cfg)


def _serialize_style(s: crud.Style) -> dict[str, Any]:
    """Serialize a Style model instance to a dictionary for API responses."""
    updated_ts = (
        int(s.updated_at.timestamp()) if getattr(s, "updated_at", None) else 0
    )
    img_url = (
        f"/api/admin/styles/{s.id}/image?t={updated_ts}"
        if getattr(s, "image_path", None)
        else None
    )
    return {
        "id": s.id,
        "name": s.name,
        "description": s.description or "",
        "prompt_template": s.prompt or "",
        "negative_prompt": getattr(s, "negative_prompt", "") or "",
        "image_url": img_url,
    }


@router.get("/styles")
def list_admin_styles(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
    """List styles for administration."""
    styles = crud.list_styles(session)
    return [_serialize_style(s) for s in styles]


@router.get("/styles/{style_id}/image")
def get_admin_style_image(
    style_id: int,
    session: Session = Depends(get_session),
) -> FileResponse:
    """Serve the thumbnail image for a style preset."""
    style = crud.get_style(session, style_id)
    if not style or not style.image_path:
        raise HTTPException(status_code=404, detail="Style image not found")
    img_path = settings.data_dir / "styles" / f"{style_id}.webp"
    if not img_path.exists():
        raise HTTPException(status_code=404, detail="Style image file missing")
    return FileResponse(
        path=img_path,
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=60"},
    )


@router.post("/styles")
async def save_admin_style(
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Create or update a style preset with optional thumbnail image."""
    content_type = request.headers.get("content-type", "")
    image_file: UploadFile | None = None
    style_id: int | None = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        name = str(form.get("name") or "").strip()
        description = str(form.get("description") or "").strip()
        prompt = str(form.get("prompt_template") or form.get("prompt") or "").strip()
        raw_id = form.get("id")
        if raw_id:
            try:
                style_id = int(str(raw_id))
            except ValueError:
                pass
        upload = form.get("image")
        if isinstance(upload, UploadFile) and upload.filename:
            image_file = upload
    else:
        payload = await request.json()
        name = str(payload.get("name") or "").strip()
        description = str(payload.get("description") or "").strip()
        prompt = str(payload.get("prompt_template") or payload.get("prompt") or "").strip()
        raw_id = payload.get("id")
        if raw_id:
            try:
                style_id = int(str(raw_id))
            except ValueError:
                pass

    if not name:
        raise HTTPException(status_code=400, detail="Style name is required.")
    if len(name) > 30:
        raise HTTPException(
            status_code=400, detail="Style name must not exceed 30 characters."
        )
    if len(description) > 120:
        raise HTTPException(
            status_code=400, detail="Description must not exceed 120 characters."
        )
    if not prompt:
        raise HTTPException(
            status_code=400, detail="Prompt template is required."
        )
    if len(prompt) > 1000:
        raise HTTPException(
            status_code=400, detail="Prompt must not exceed 1000 characters."
        )

    if style_id:
        style = crud.get_style(session, style_id)
        if not style:
            raise HTTPException(status_code=404, detail="Style not found.")
        existing = crud.get_style_by_name(session, name)
        if existing and existing.id != style.id:
            raise HTTPException(
                status_code=400,
                detail=f"A style named '{name}' already exists.",
            )
        style = crud.update_style(
            session, style, name=name, description=description, prompt=prompt
        )
    else:
        existing = crud.get_style_by_name(session, name)
        if existing:
            raise HTTPException(
                status_code=400,
                detail=f"A style named '{name}' already exists.",
            )
        style = crud.create_style(
            session,
            name=name,
            description=description,
            prompt=prompt,
            image_path=None,
        )

    if image_file:
        image_data = await image_file.read()
        if image_data:
            if len(image_data) > 5 * 1024 * 1024:
                raise HTTPException(
                    status_code=400, detail="Image must not exceed 5 MB."
                )
            img_dir = settings.data_dir / "styles"
            ensure_dir(img_dir)
            img_path = img_dir / f"{style.id}.webp"
            try:
                with io.BytesIO(image_data) as buf:
                    pil_img = Image.open(buf)
                    pil_img = ImageOps.exif_transpose(pil_img)
                    pil_img = pil_img.convert("RGB")
                    thumb_size = min(pil_img.width, pil_img.height, 256)
                    pil_img.thumbnail((thumb_size, thumb_size), Image.Resampling.LANCZOS)
                    out_buf = io.BytesIO()
                    pil_img.save(out_buf, format="WEBP", quality=85)
                    img_path.write_bytes(out_buf.getvalue())
                style = crud.update_style(
                    session, style, image_path=img_path.as_posix()
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=400, detail=f"Image processing error: {exc}"
                )

    return _serialize_style(style)


@router.delete("/styles/{style_id}")
def delete_admin_style(
    style_id: int,
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    """Delete a style preset."""
    s = crud.get_style(session, style_id)
    if not s:
        raise HTTPException(status_code=404, detail="Style not found")

    crud.delete_style(session, s)
    return {"success": True}


def _get_preview_model_config_id() -> int | None:
    """Return configured model_config_id for style preview generation, or None."""
    config_file = settings.data_dir / "style_preview_config.json"
    if config_file.exists():
        try:
            data = json.loads(config_file.read_text(encoding="utf-8"))
            val = data.get("model_config_id")
            return int(val) if val is not None else None
        except Exception:
            return None
    return None


def _set_preview_model_config_id(model_config_id: int) -> None:
    """Persist configured model_config_id for style preview generation."""
    config_file = settings.data_dir / "style_preview_config.json"
    ensure_dir(config_file.parent)
    config_file.write_text(
        json.dumps({"model_config_id": model_config_id}, indent=2), encoding="utf-8"
    )


@router.get("/styles/preview-settings")
def get_style_preview_settings(
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Return the currently configured model for style preview generation."""
    saved_id = _get_preview_model_config_id()
    model_configs = crud.list_model_configs(session)
    selected_id = saved_id
    if not any(m.id == selected_id for m in model_configs) and model_configs:
        selected_id = model_configs[0].id

    return {
        "model_config_id": selected_id,
        "models": [
            {"id": m.id, "name": m.name, "provider": m.provider, "model": m.model}
            for m in model_configs
        ],
    }


@router.post("/styles/preview-settings")
def update_style_preview_settings(
    payload: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Update the default model configuration used for style preview generation."""
    model_config_id = payload.get("model_config_id")
    if not model_config_id:
        raise HTTPException(status_code=400, detail="model_config_id is required.")

    cfg = crud.get_model_config(session, int(model_config_id))
    if not cfg:
        raise HTTPException(status_code=404, detail="Model configuration not found.")

    _set_preview_model_config_id(cfg.id)
    return {"success": True, "model_config_id": cfg.id, "name": cfg.name}


def _format_style_preview_prompt(style: crud.Style, custom_prompt: str | None = None) -> str:
    """Format prompt for style preview generation, resolving {prompt} placeholder."""
    base = (custom_prompt or "").strip() or style.prompt
    if "{prompt}" in base:
        return base.replace("{prompt}", "a scenic landscape with mountains and a lake").strip(", ")
    return base.strip()


@router.post("/styles/generate-missing-previews")
def generate_missing_style_previews(
    background_tasks: BackgroundTasks,
    payload: dict[str, Any] | None = None,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Trigger background generation for preview thumbnails of all styles missing an image."""
    from app.api.generation import generation_service

    styles = crud.list_styles(session)
    missing_styles: list[crud.Style] = []
    for style in styles:
        img_path = settings.data_dir / "styles" / f"{style.id}.webp"
        if not style.image_path or not img_path.exists():
            missing_styles.append(style)

    if not missing_styles:
        return {
            "success": True,
            "count": 0,
            "job_ids": [],
            "message": "All styles already have preview images.",
        }

    model_config_id = (payload or {}).get("model_config_id") if payload else None
    if not model_config_id:
        model_config_id = _get_preview_model_config_id()

    if model_config_id:
        model_config = crud.get_model_config(session, int(model_config_id))
    else:
        model_configs = crud.list_model_configs(session)
        model_config = model_configs[0] if model_configs else None

    if not model_config:
        raise HTTPException(
            status_code=400, detail="No model configuration available."
        )

    job_ids: list[int] = []
    for style in missing_styles:
        user_prompt = _format_style_preview_prompt(style)
        generation = generation_service.create_generation_for_style(
            session, style, model_config, user_prompt
        )
        generation_service.enqueue(background_tasks, generation.id)
        job_ids.append(generation.id)

    return {
        "success": True,
        "count": len(job_ids),
        "job_ids": job_ids,
        "model_name": model_config.name,
    }


@router.post("/styles/{style_id}/generate-preview")
def generate_style_preview(
    style_id: int,
    background_tasks: BackgroundTasks,
    payload: dict[str, Any] | None = None,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Trigger background generation for a style preview thumbnail."""
    from app.api.generation import generation_service

    style = crud.get_style(session, style_id)
    if not style:
        raise HTTPException(status_code=404, detail="Style not found.")

    model_config_id = (payload or {}).get("model_config_id") if payload else None
    if not model_config_id:
        model_config_id = _get_preview_model_config_id()

    if model_config_id:
        model_config = crud.get_model_config(session, int(model_config_id))
    else:
        model_configs = crud.list_model_configs(session)
        model_config = model_configs[0] if model_configs else None

    if not model_config:
        raise HTTPException(
            status_code=400, detail="No model configuration available."
        )

    user_prompt = _format_style_preview_prompt(
        style, (payload or {}).get("prompt") if payload else None
    )
    generation = generation_service.create_generation_for_style(
        session, style, model_config, user_prompt
    )
    generation_service.enqueue(background_tasks, generation.id)
    return {"job_id": generation.id, "model_name": model_config.name}


@router.post("/styles/restore-defaults")
def restore_styles_defaults(session: Session = Depends(get_session)) -> dict[str, Any]:
    """Restore all default style presets to their standard definitions."""
    result = restore_default_styles(session, overwrite=True)
    return {
        "success": True,
        "message": (
            f"{result['created']} created, {result['updated']} updated "
            f"({result['total']} total)."
        ),
        **result,
    }


@router.get("/users")
def list_admin_users(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
    """List all studio users."""
    return [user_service.serialize_user(u) for u in crud.list_users(session)]


@router.post("/users")
def create_admin_user(
    payload: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Create a new user account with validated username, password, role and e-mail."""
    try:
        user = user_service.create_user(
            session,
            username=str(payload.get("username", "")),
            password=str(payload.get("password", "")),
            role=str(payload.get("role", "user")),
            email=payload.get("email") or None,
            display_name=payload.get("display_name") or None,
            is_active=bool(payload.get("is_active", True)),
        )
    except UserServiceError as exc:
        raise raise_http(exc) from exc
    return user_service.serialize_user(user)


def _get_user_or_404(session: Session, user_id: int) -> User:
    user = crud.get_user(session, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@router.patch("/users/{user_id}")
def update_admin_user(
    user_id: int,
    payload: dict[str, Any],
    session: Session = Depends(get_session),
    acting_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Update a user's profile fields, role or active flag.

    Guards prevent admins from locking themselves out or removing the last admin.
    """
    user = _get_user_or_404(session, user_id)
    allowed = ("username", "email", "display_name", "role", "is_active")
    fields = {key: payload[key] for key in allowed if key in payload}
    try:
        updated = user_service.admin_update_user(
            session, acting_user=acting_user, user=user, fields=fields
        )
    except UserServiceError as exc:
        raise raise_http(exc) from exc
    return user_service.serialize_user(updated)


@router.post("/users/{user_id}/password")
def set_admin_user_password(
    user_id: int,
    payload: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    """Set a new password for a user and sign out all of their sessions."""
    user = _get_user_or_404(session, user_id)
    try:
        user_service.set_password(session, user, str(payload.get("password", "")))
    except UserServiceError as exc:
        raise raise_http(exc) from exc
    return {"success": True}


@router.post("/users/{user_id}/reset-link")
def create_admin_user_reset_link(
    user_id: int,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Create a single-use password reset link the admin can hand over to the user."""
    user = _get_user_or_404(session, user_id)
    if not user.is_active:
        raise HTTPException(status_code=400, detail="Activate the account before creating a reset link.")
    raw_token, expires_at = user_service.create_reset_token(session, user)
    return {
        "reset_url": user_service.build_reset_url(str(request.base_url), raw_token),
        "expires_at": expires_at.isoformat(),
    }


@router.delete("/users/{user_id}")
def delete_admin_user(
    user_id: int,
    session: Session = Depends(get_session),
    acting_user: User = Depends(require_admin),
) -> dict[str, bool]:
    """Delete a user account (not yourself, never the last active admin)."""
    user = _get_user_or_404(session, user_id)
    try:
        user_service.delete_user(session, acting_user=acting_user, user=user)
    except UserServiceError as exc:
        raise raise_http(exc) from exc
    return {"success": True}


@router.get("/settings")
def get_admin_settings(session: Session = Depends(get_session)) -> dict[str, Any]:
    """Return the studio-wide UI settings."""
    return app_settings_service.get_ui_settings(session)


@router.put("/settings")
def update_admin_settings(
    payload: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Update studio-wide UI settings (e.g. ``show_token_usage``)."""
    try:
        return app_settings_service.update_ui_settings(session, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/system")
def get_system_diagnostics(session: Session = Depends(get_session)) -> dict[str, Any]:
    """Get system and storage info."""
    total_assets = session.query(crud.Asset).count()
    total_generations = session.query(crud.Generation).count()

    total_bytes, free_bytes = 0, 0
    try:
        stat = shutil.disk_usage(str(settings.data_dir))
        total_bytes = stat.used
        free_bytes = stat.free
    except Exception:
        pass

    return {
        "app_version": settings.app_version,
        "app_name": settings.app_name,
        "storage_dir": str(settings.data_dir),
        "storage_used_bytes": total_bytes,
        "storage_free_bytes": free_bytes,
        "total_assets": total_assets,
        "total_generations": total_generations,
        "python_version": sys.version.split()[0],
    }


@router.get("/export/all")
def export_all_data(session: Session = Depends(get_session)) -> Response:
    """Export complete backup of profiles, models, and styles as JSON."""
    data = export_all(session)
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    filename = f"lumigen_backup_{timestamp}.json"
    return Response(
        content=json.dumps(data, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/export/styles")
def export_styles_data(session: Session = Depends(get_session)) -> Response:
    """Export styles metadata as a JSON file."""
    data = export_styles(session)
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    filename = f"lumigen_styles_{timestamp}.json"
    return Response(
        content=json.dumps(data, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/export/styles-zip")
def export_styles_zip_data(session: Session = Depends(get_session)) -> Response:
    """Export styles and their preview thumbnails as a ZIP archive."""
    styles_dir = settings.data_dir / "styles"
    zip_bytes = export_styles_zip(session, styles_dir)
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    filename = f"lumigen_styles_{timestamp}.zip"
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/import")
async def import_data(
    file: UploadFile = File(...),
    conflict_strategy: str = Form(default="overwrite"),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Import data from a JSON backup file or ZIP archive."""
    if conflict_strategy not in {"skip", "overwrite", "rename"}:
        conflict_strategy = "overwrite"

    content = await file.read()
    filename = (file.filename or "").lower()

    if filename.endswith(".zip") or content.startswith(b"PK\x03\x04"):
        styles_dir = settings.data_dir / "styles"
        import_result = import_styles_zip(
            session, content, styles_dir, conflict_strategy=conflict_strategy
        )
        return {
            "success": True,
            "imported": {
                "styles_created": import_result.created,
                "styles_updated": import_result.updated,
                "styles_skipped": import_result.skipped,
                "styles_failed": import_result.failed,
            },
        }

    try:
        data = json.loads(content.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}")

    imported_counts: dict[str, int] = {}

    if isinstance(data, dict):
        error, _version, profiles_data, models_data, styles_data = validate_import_payload(data)
        if error:
            raise HTTPException(status_code=400, detail=error)

        if models_data:
            res_models = import_models(session, models_data, conflict_strategy)
            imported_counts["models"] = res_models.created + res_models.updated
        if profiles_data:
            res_profiles = import_profiles(session, profiles_data, conflict_strategy)
            imported_counts["profiles"] = res_profiles.created + res_profiles.updated
        if styles_data:
            res_styles = import_styles(session, styles_data, conflict_strategy)
            imported_counts["styles"] = res_styles.created + res_styles.updated

    elif isinstance(data, list):
        res_styles = import_styles(session, data, conflict_strategy)
        imported_counts["styles"] = res_styles.created + res_styles.updated
    else:
        raise HTTPException(
            status_code=400,
            detail="Unexpected JSON format (object or list expected).",
        )

    return {
        "success": True,
        "imported": imported_counts,
    }


# --- Upscale Models Management ---


@router.get("/upscale/discover-models")
async def discover_upscale_models(
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Discover available image-to-image upscale models from FAL.ai."""
    fal_key = model_config_service.get_default_api_key("fal")
    models = await fal_upscale_service.discover_upscale_models(api_key=fal_key)
    return {"models": models, "count": len(models)}


@router.get("/upscale-models")
def list_admin_upscale_models(
    session: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    """List all configured Topaz/FAL upscale models."""
    models = crud.list_topaz_upscale_models(session, enabled_only=False)
    return [
        {
            "id": m.id,
            "name": m.name,
            "model_identifier": m.model_identifier,
            "params_json": m.params_json or {},
            "is_enabled": m.is_enabled,
            "is_default": getattr(m, "is_default", False),
            "created_at": m.created_at.isoformat() if m.created_at else "",
            "updated_at": m.updated_at.isoformat() if m.updated_at else "",
        }
        for m in models
    ]


@router.post("/upscale-models")
def create_admin_upscale_model(
    payload: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Create a new upscale model configuration."""
    name = str(payload.get("name") or "").strip()
    model_identifier = str(payload.get("model_identifier") or "").strip()
    is_enabled = bool(payload.get("is_enabled", True))
    is_default = bool(payload.get("is_default", False))
    params_json = payload.get("params_json") or {}

    if not name or not model_identifier:
        raise HTTPException(status_code=400, detail="Name and model identifier are required.")

    existing = crud.get_topaz_upscale_model_by_name(session, name)
    if existing:
        raise HTTPException(status_code=400, detail=f"An upscale model named '{name}' already exists.")

    model = crud.create_topaz_upscale_model(
        session,
        name=name,
        model_identifier=model_identifier,
        params_json=params_json,
        is_enabled=is_enabled,
        is_default=is_default,
    )
    return {
        "id": model.id,
        "name": model.name,
        "model_identifier": model.model_identifier,
        "params_json": model.params_json,
        "is_enabled": model.is_enabled,
        "is_default": model.is_default,
    }


@router.put("/upscale-models/{model_id}")
def update_admin_upscale_model(
    model_id: int,
    payload: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Update an existing upscale model configuration."""
    model = crud.get_topaz_upscale_model(session, model_id)
    if not model:
        raise HTTPException(status_code=404, detail="Upscale model not found.")

    name = str(payload.get("name") or model.name).strip()
    model_identifier = str(payload.get("model_identifier") or model.model_identifier).strip()

    if not name or not model_identifier:
        raise HTTPException(status_code=400, detail="Name and model identifier are required.")

    if name != model.name:
        existing = crud.get_topaz_upscale_model_by_name(session, name)
        if existing and existing.id != model_id:
            raise HTTPException(status_code=400, detail=f"An upscale model named '{name}' already exists.")

    fields: dict[str, Any] = {
        "name": name,
        "model_identifier": model_identifier,
    }
    if "is_enabled" in payload:
        fields["is_enabled"] = bool(payload["is_enabled"])
    if "is_default" in payload:
        fields["is_default"] = bool(payload["is_default"])
    if "params_json" in payload:
        fields["params_json"] = payload["params_json"] or {}

    updated = crud.update_topaz_upscale_model(session, model, **fields)
    return {
        "id": updated.id,
        "name": updated.name,
        "model_identifier": updated.model_identifier,
        "params_json": updated.params_json,
        "is_enabled": updated.is_enabled,
        "is_default": updated.is_default,
    }


@router.delete("/upscale-models/{model_id}")
def delete_admin_upscale_model(
    model_id: int,
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    """Delete an upscale model configuration."""
    model = crud.get_topaz_upscale_model(session, model_id)
    if not model:
        raise HTTPException(status_code=404, detail="Upscale model not found.")

    crud.delete_topaz_upscale_model(session, model)
    return {"success": True}


@router.post("/upscale-models/{model_id}/toggle")
def toggle_admin_upscale_model(
    model_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Toggle active/enabled state of an upscale model."""
    model = crud.get_topaz_upscale_model(session, model_id)
    if not model:
        raise HTTPException(status_code=404, detail="Upscale model not found.")

    model.is_enabled = not model.is_enabled
    session.add(model)
    session.commit()
    session.refresh(model)
    return {"id": model.id, "is_enabled": model.is_enabled}


@router.post("/upscale-models/{model_id}/set-default")
def set_default_admin_upscale_model(
    model_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Designate an upscale model as the studio default."""
    target = crud.set_default_topaz_upscale_model(session, model_id)
    if not target:
        raise HTTPException(status_code=404, detail="Upscale model not found.")
    return {"id": target.id, "is_default": True}
