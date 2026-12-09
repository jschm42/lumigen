"""Generation REST API routes."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy.orm import Session, object_session

from app.config import get_settings
from app.db import crud
from app.db.engine import get_session
from app.providers.fal_upscale_adapter import FalUpscaleService
from app.providers.registry import ProviderRegistry
from app.services.agentic_service import AgenticService
from app.services.app_settings_service import AppSettingsService
from app.services.enhancement_service import EnhancementService
from app.services.generation_service import AnimationEditError, GenerationService
from app.services.model_config_service import ModelConfigService
from app.services.sidecar_service import SidecarService
from app.services.storage_service import StorageService
from app.services.thumbnail_service import ThumbnailService
from app.services.upscale_service import UpscaleService
from app.services.usage_service import build_pricing, compute_usage, sum_usage

router = APIRouter(tags=["generation"])
settings = get_settings()
app_settings_service = AppSettingsService()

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


@router.post("/generate")
async def api_generate_submit(
    request: Request,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Submit a prompt generation job and return the job_id."""
    content_type = request.headers.get("content-type", "")

    input_files: list[Any] = []
    if content_type.startswith("application/json"):
        payload = await request.json()
        prompt = payload.get("prompt", "").strip()
        negative_prompt = payload.get("negative_prompt")
        profile_id = payload.get("profile_id")
        model_config_id = payload.get("model_config_id")
        # Omitted or empty: the profile's format applies; a profile without one leaves it to the prompt.
        aspect_ratio = str(payload.get("aspect_ratio") or "").strip()
        resolution = payload.get("resolution", "1K")
        image_size = payload.get("image_size", "")
        fal_aspect_ratio = payload.get("fal_aspect_ratio", "")
        fal_resolution = payload.get("fal_resolution", "")
        google_aspect_ratio = payload.get("google_aspect_ratio", "")
        google_resolution = payload.get("google_resolution", "")
        width = payload.get("width")
        height = payload.get("height")
        n_images = payload.get("n_images")
        seed = payload.get("seed")
        conversation = payload.get("conversation", "")
        style_id = payload.get("style_id")
        upscale_model = payload.get("upscale_model", "__profile__")
        input_image_asset_id = payload.get("asset_id") or payload.get("input_image_asset_id")
        raw_category_ids = payload.get("category_ids")
        media_type = payload.get("media_type")
        duration = payload.get("duration")
        generate_audio = payload.get("generate_audio")
        output_format = payload.get("output_format")
        is_agentic = bool(payload.get("is_agentic", False))
        min_images = payload.get("min_images")
        max_images = payload.get("max_images")
        llm_model = payload.get("llm_model")
        agentic_kind = payload.get("agentic_kind")
        animation_payload = payload.get("animation")
    else:
        form = await request.form()
        prompt = str(form.get("prompt", "")).strip()
        negative_prompt = str(form.get("negative_prompt")) if form.get("negative_prompt") else None
        profile_id = int(form.get("profile_id")) if form.get("profile_id") else None
        model_config_id = int(form.get("model_config_id")) if form.get("model_config_id") else None
        aspect_ratio = str(form.get("aspect_ratio") or "").strip()
        resolution = str(form.get("resolution", "1K"))
        image_size = str(form.get("image_size", ""))
        fal_aspect_ratio = str(form.get("fal_aspect_ratio", ""))
        fal_resolution = str(form.get("fal_resolution", ""))
        google_aspect_ratio = str(form.get("google_aspect_ratio", ""))
        google_resolution = str(form.get("google_resolution", ""))
        width = form.get("width")
        height = form.get("height")
        n_images = form.get("n_images")
        seed = str(form.get("seed")) if form.get("seed") else None
        conversation = str(form.get("conversation", ""))
        style_id = str(form.get("style_id")) if form.get("style_id") else None
        upscale_model = str(form.get("upscale_model", "__profile__"))
        input_image_asset_id = form.get("asset_id") or form.get("input_image_asset_id")
        raw_category_ids = form.getlist("category_ids") or form.getlist("category_ids[]") or None
        media_type = form.get("media_type")
        duration = form.get("duration")
        generate_audio = form.get("generate_audio")
        output_format = form.get("output_format")
        is_agentic = str(form.get("is_agentic", "")).strip().lower() in {"1", "true", "yes", "on"}
        min_images = form.get("min_images")
        max_images = form.get("max_images")
        llm_model = form.get("llm_model")
        agentic_kind = form.get("agentic_kind")
        animation_payload = {
            "loop": form.get("animation_loop"),
            "frame_ms": form.get("animation_frame_ms"),
            "transparent": form.get("animation_transparent"),
            "output": form.get("animation_output"),
        }

        # Collect uploaded image files from form
        for key in ("images", "input_images"):
            files = form.getlist(key)
            for f in files:
                if hasattr(f, "filename") and f.filename:
                    input_files.append(f)

    if not prompt:
        raise HTTPException(status_code=400, detail="Prompt is required")

    category_ids: list[int] | None = None
    if raw_category_ids is not None:
        category_ids = []
        for item in raw_category_ids:
            if isinstance(item, int):
                category_ids.append(item)
            elif isinstance(item, str) and item.strip().isdigit():
                category_ids.append(int(item.strip()))

    overrides: dict[str, Any] = {}

    if style_id:
        try:
            s_obj = crud.get_style(session, int(style_id))
            if s_obj and s_obj.prompt:
                prompt = s_obj.prompt.replace("{prompt}", prompt) if "{prompt}" in s_obj.prompt else f"{prompt}, {s_obj.prompt}"
            if s_obj and getattr(s_obj, "negative_prompt", None):
                negative_prompt = f"{negative_prompt or ''}, {getattr(s_obj, 'negative_prompt')}".strip(", ")
            if s_obj:
                overrides["style_id"] = s_obj.id
                overrides["selected_style_ids"] = [s_obj.id]
                overrides["selected_style_names"] = [s_obj.name]
        except (ValueError, TypeError):
            pass

    profile = None
    if profile_id:
        profile = crud.get_profile(session, profile_id)
    if not profile:
        # "No profile" must not silently apply another profile's model params, seed or prompt.
        profile = _default_profile(session)

    import base64

    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.db.models import Asset
    from app.main import (
        MAX_INPUT_IMAGES,
        _sanitize_mime_type,
        _session_input_base_dir,
        apply_fal_image_config,
        apply_google_image_config,
        apply_openrouter_image_config,
        build_chat_session_token,
    )

    conversation_value = (conversation or "").strip()
    if not conversation_value:
        conversation_value = build_chat_session_token()
    overrides["chat_session_id"] = conversation_value

    chat_session = crud.get_chat_session(session, conversation_value)
    if not chat_session:
        raw_prompt = prompt.strip().replace("\r\n", " ").replace("\n", " ")
        cleaned_title = raw_prompt[:40].rsplit(" ", 1)[0] if len(raw_prompt) > 40 else raw_prompt
        cleaned_title = cleaned_title.strip() or "Neue Session"
        crud.create_chat_session(
            session,
            chat_session_id=conversation_value,
            title=cleaned_title,
            last_profile_id=profile.id if profile else None,
            last_model_config_id=model_config_id,
        )

    if output_format:
        normalized_fmt = str(output_format).strip().lower().lstrip(".")
        if normalized_fmt not in {"png", "jpeg", "jpg", "webp", "svg"}:
            raise HTTPException(status_code=400, detail="Unsupported output format")
        overrides["output_format"] = normalized_fmt

    resolved_model_cfg = None
    if model_config_id:
        model_cfg = crud.get_model_config(session, model_config_id)
        if model_cfg:
            resolved_model_cfg = model_cfg
            overrides["model_config_id"] = model_cfg.id
            overrides["provider"] = model_cfg.provider
            overrides["model"] = model_cfg.model
            overrides["model_name"] = model_cfg.name
            cfg_params = getattr(model_cfg, "generic_params", None)
            if isinstance(cfg_params, dict) and "output_format" in cfg_params and "output_format" not in overrides:
                overrides["output_format"] = str(cfg_params["output_format"]).strip().lower().lstrip(".")
    elif getattr(profile, "model_config_id", None):
        model_cfg = crud.get_model_config(session, profile.model_config_id)
        if model_cfg:
            resolved_model_cfg = model_cfg
            overrides["model_config_id"] = model_cfg.id
            overrides["provider"] = model_cfg.provider
            overrides["model"] = model_cfg.model
            overrides["model_name"] = model_cfg.name
            cfg_params = getattr(model_cfg, "generic_params", None)
            if isinstance(cfg_params, dict) and "output_format" in cfg_params and "output_format" not in overrides:
                overrides["output_format"] = str(cfg_params["output_format"]).strip().lower().lstrip(".")

    provider_value = str(overrides.get("provider") or profile.provider or "").strip().lower()

    # Process and encode input images
    encoded_images: list[dict[str, str]] = []

    # 1. DB-persisted session input images
    session_input_images = crud.list_session_input_images(session, conversation_value)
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
            if absolute_path.exists():
                with open(absolute_path, "rb") as f_img:
                    encoded_images.append({
                        "name": row.file_name or f"asset_{asset.id}",
                        "mime": row.mime_type or asset.mime,
                        "b64": base64.b64encode(f_img.read()).decode("ascii"),
                    })
        elif row.source_type == "uploaded" and row.original_file_path:
            try:
                absolute_path = storage_service.resolve_managed_path(
                    _session_input_base_dir(),
                    row.original_file_path,
                )
                if absolute_path.exists():
                    with open(absolute_path, "rb") as f_img:
                        encoded_images.append({
                            "name": row.file_name or "input",
                            "mime": _sanitize_mime_type(row.mime_type),
                            "b64": base64.b64encode(f_img.read()).decode("ascii"),
                        })
            except ValueError:
                pass

    def _parse_int(val: Any) -> int | None:
        if val is None or val == "":
            return None
        try:
            return int(val)
        except (ValueError, TypeError):
            return None

    # 2. Asset ID from form/json
    parsed_asset_id = _parse_int(input_image_asset_id)
    if parsed_asset_id:
        asset = session.scalar(
            select(Asset)
            .options(selectinload(Asset.generation))
            .where(Asset.id == parsed_asset_id)
        )
        if asset and asset.generation:
            absolute_path = generation_service.asset_absolute_path(asset, which="file")
            if absolute_path.exists():
                with open(absolute_path, "rb") as f_img:
                    encoded_images.append({
                        "name": f"asset_{asset.id}",
                        "mime": asset.mime,
                        "b64": base64.b64encode(f_img.read()).decode("ascii"),
                    })

    # 3. Direct uploaded files
    for upload in input_files:
        content_type = (getattr(upload, "content_type", None) or "").lower()
        if not content_type.startswith("image/"):
            continue
        file_bytes = await upload.read()
        if file_bytes:
            encoded_images.append({
                "name": getattr(upload, "filename", "input") or "input",
                "mime": content_type,
                "b64": base64.b64encode(file_bytes).decode("ascii"),
            })

    if encoded_images:
        overrides["input_images"] = encoded_images[:MAX_INPUT_IMAGES]

    # Provider specific sizing & dimension overrides
    if provider_value == "openrouter":
        params_json_copy = dict(profile.params_json or {})
        effective_image_size = str(image_size or "").strip()
        if not effective_image_size:
            existing_cfg = params_json_copy.get("image_config")
            has_profile_size = isinstance(existing_cfg, dict) and bool(
                str(existing_cfg.get("image_size") or "").strip()
            )
            res_candidate = str(resolution or "").strip().upper()
            if not has_profile_size and res_candidate in {"0.5K", "2K", "4K"}:
                effective_image_size = res_candidate
        params_json_with_overrides = apply_openrouter_image_config(
            params_json=params_json_copy,
            provider=provider_value,
            aspect_ratio=aspect_ratio,
            image_size=effective_image_size,
            allow_clear=False,
        )
        overrides["params_json"] = params_json_with_overrides
    elif provider_value == "fal":
        params_json_copy = dict(profile.params_json or {})
        params_json_with_overrides = apply_fal_image_config(
            params_json=params_json_copy,
            provider=provider_value,
            fal_aspect_ratio=fal_aspect_ratio,
            fal_resolution=fal_resolution or resolution,
            allow_clear=False,
        )
        overrides["params_json"] = params_json_with_overrides
    elif provider_value == "google":
        params_json_copy = dict(profile.params_json or {})
        params_json_with_overrides = apply_google_image_config(
            params_json=params_json_copy,
            provider=provider_value,
            google_aspect_ratio=google_aspect_ratio or aspect_ratio,
            google_resolution=google_resolution or resolution,
            allow_clear=False,
        )
        overrides["params_json"] = params_json_with_overrides
    else:
        # Standard custom width / height
        w_val = _parse_int(width)
        h_val = _parse_int(height)
        if w_val and w_val > 0:
            overrides["width"] = w_val
        if h_val and h_val > 0:
            overrides["height"] = h_val

    # Video generation parameters (Seedance, FAL video models)
    video_params: dict[str, Any] = {}
    media_type_value = str(media_type or "").strip().lower()
    if media_type_value in {"image", "video"}:
        video_params["media_type"] = media_type_value
    duration_val = _parse_int(duration)
    if duration_val is not None and duration_val > 0:
        video_params["duration"] = duration_val
    if generate_audio is not None and generate_audio != "":
        if isinstance(generate_audio, bool):
            video_params["generate_audio"] = generate_audio
        else:
            video_params["generate_audio"] = str(generate_audio).strip().lower() in {
                "1", "true", "on", "yes",
            }
    if video_params:
        params_json_base = overrides.get("params_json")
        if not isinstance(params_json_base, dict):
            params_json_base = dict(profile.params_json or {})
        overrides["params_json"] = {**params_json_base, **video_params}

    if aspect_ratio:
        overrides["aspect_ratio"] = aspect_ratio
    if resolution:
        overrides["resolution"] = resolution

    n_images_val = _parse_int(n_images)
    if n_images_val is not None:
        overrides["n_images"] = max(1, min(8, n_images_val))

    if seed is not None and seed != "":
        parsed_seed = _parse_int(seed)
        if parsed_seed is not None:
            overrides["seed"] = parsed_seed

    if negative_prompt:
        overrides["negative_prompt"] = negative_prompt

    # Upscale overrides
    upscale_choice = (upscale_model or "__profile__").strip()
    if upscale_choice == "__none__":
        overrides["upscale_provider"] = None
        overrides["upscale_model"] = None
        overrides["upscale_topaz_model_id"] = None
    elif upscale_choice == "fal":
        overrides["upscale_provider"] = "fal"
        overrides["upscale_model"] = None
        overrides["upscale_topaz_model_id"] = None
    elif upscale_choice.startswith("falm:") or upscale_choice.startswith("topaz:"):
        fal_model_id = _parse_int(upscale_choice.split(":", 1)[1])
        if fal_model_id:
            fal_model = crud.get_topaz_upscale_model(session, fal_model_id)
            if fal_model and fal_model.is_enabled:
                overrides["upscale_provider"] = "fal"
                overrides["upscale_model"] = fal_model.model_identifier
                overrides["upscale_topaz_model_id"] = fal_model.id
    elif upscale_choice.startswith("local:"):
        local_model = upscale_choice.split(":", 1)[1]
        if upscale_service.is_available():
            overrides["upscale_provider"] = "local"
            overrides["upscale_model"] = local_model

    if category_ids is not None:
        overrides["category_ids"] = category_ids

    if is_agentic:
        overrides["is_agentic"] = True
        min_val = _parse_int(min_images) if min_images is not None else None
        max_val = _parse_int(max_images) if max_images is not None else None
        if min_val is not None and min_val > 0:
            overrides["min_images"] = max(1, min(min_val, 16))
        else:
            overrides["min_images"] = None

        if max_val is not None and max_val > 0:
            effective_min = overrides.get("min_images") or 1
            overrides["max_images"] = max(effective_min, min(max_val, 16))
        else:
            overrides["max_images"] = None

        if llm_model:
            overrides["llm_model"] = str(llm_model).strip()

        kind = str(agentic_kind or "set").strip().lower()
        if kind not in {"set", "animation"}:
            raise HTTPException(status_code=400, detail="agentic_kind must be 'set' or 'animation'.")
        overrides["agentic_kind"] = kind
        if kind == "animation":
            _apply_animation_overrides(
                session,
                overrides,
                animation_payload,
                provider=provider_value,
                model=str(overrides.get("model") or profile.model or ""),
                model_cfg=resolved_model_cfg,
                min_images=min_images,
                max_images=max_images,
            )

    generation = generation_service.create_generation_from_profile(
        session,
        profile,
        prompt,
        overrides=overrides or None,
    )
    generation_service.enqueue(background_tasks, generation.id)

    return {
        "job_id": generation.id,
        "status": generation.status,
        "session_token": conversation_value,
    }


DEFAULT_PROFILE_NAME = "Default"


def _default_profile(session: Session) -> Any:
    """Return the neutral profile used when the user selects "No profile".

    Reuses a profile named ``Default`` (case-insensitive) or creates one with
    neutral settings. Never falls back to an arbitrary user profile, whose
    provider-specific params, seed or base prompt would leak into the request.
    """
    for candidate in crud.list_profiles(session):
        if str(candidate.name or "").strip().lower() == DEFAULT_PROFILE_NAME.lower():
            return candidate
    storage_templates = crud.list_storage_templates(session)
    tmpl_id = storage_templates[0].id if storage_templates else 1
    return crud.create_profile(
        session,
        name=DEFAULT_PROFILE_NAME,
        aspect_ratio="1:1",
        storage_template_id=tmpl_id,
    )


ANIMATION_IMAGE_INPUT_ERROR = (
    "The selected model does not support image input, which is required for animations. "
    "Choose an edit-capable or video model, or enable image input for this model in the admin settings."
)


def _apply_animation_overrides(
    session: Session,
    overrides: dict[str, Any],
    animation_payload: Any,
    *,
    provider: str,
    model: str,
    model_cfg: Any,
    min_images: Any,
    max_images: Any,
) -> None:
    """Validate an agentic animation request and store its options in *overrides*.

    Rejects models without (known) image-input support with HTTP 422 before a
    generation is queued, caps the frame bounds by the studio frame limit and
    normalizes loop mode, frame duration and transparency.
    """
    from app.services.animation_service import LOOP_MODES, OUTPUT_FORMATS

    if provider_registry.media_type_for(provider, model) == "video":
        raise HTTPException(
            status_code=422,
            detail="Video models are not supported for GIF animations yet. Choose an edit-capable image model.",
        )
    explicit = getattr(model_cfg, "supports_image_input", None) if model_cfg is not None else None
    if not provider_registry.supports_image_input(provider, model, explicit):
        raise HTTPException(status_code=422, detail=ANIMATION_IMAGE_INPUT_ERROR)

    ui_settings = app_settings_service.get_ui_settings(session)
    frame_limit = int(ui_settings["animation_max_frames"])

    def _bounded(value: Any) -> int | None:
        try:
            parsed = int(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None
        if parsed is None or parsed <= 0:
            return None
        return max(2, min(parsed, frame_limit))

    min_frames = _bounded(min_images)
    max_frames = _bounded(max_images)
    if min_frames and max_frames and max_frames < min_frames:
        max_frames = min_frames
    overrides["min_images"] = min_frames
    overrides["max_images"] = max_frames

    raw = animation_payload if isinstance(animation_payload, dict) else {}
    loop = str(raw.get("loop") or "").strip().lower() or None
    if loop is not None and loop not in LOOP_MODES:
        raise HTTPException(status_code=400, detail=f"animation.loop must be one of: {', '.join(LOOP_MODES)}.")
    frame_ms_raw = raw.get("frame_ms")
    frame_ms: int | None = None
    if frame_ms_raw not in (None, ""):
        try:
            frame_ms = max(20, min(int(frame_ms_raw), 10_000))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="animation.frame_ms must be a number.") from exc
    transparent_raw = raw.get("transparent")
    transparent = (
        transparent_raw
        if isinstance(transparent_raw, bool)
        else str(transparent_raw or "").strip().lower() in {"1", "true", "yes", "on"}
    )
    output = str(raw.get("output") or "gif").strip().lower()
    if output not in OUTPUT_FORMATS:
        raise HTTPException(status_code=400, detail=f"animation.output must be one of: {', '.join(OUTPUT_FORMATS)}.")
    overrides["animation"] = {"loop": loop, "frame_ms": frame_ms, "transparent": transparent, "output": output}


def _generation_progress(status: str, req_snapshot: dict[str, Any] | None = None) -> int:
    if status == "succeeded":
        return 100
    if status in {"failed", "cancelled", "queued"}:
        return 0
    if req_snapshot and req_snapshot.get("is_agentic"):
        total = int(req_snapshot.get("total_planned") or 1)
        curr = int(req_snapshot.get("current_item_index") or 0)
        return max(5, min(95, round((curr / total) * 100)))
    return 50


def _generation_pricing(gen: Any) -> dict[str, Any] | None:
    """Return the pricing snapshot of a generation, falling back to the current model prices.

    Generations created before pricing snapshots existed use the model configuration's
    current prices and the studio currency.
    """
    req_snapshot = gen.request_snapshot_json or {}
    if "pricing" in req_snapshot:
        pricing = req_snapshot.get("pricing")
        return pricing if isinstance(pricing, dict) else None
    session = object_session(gen)
    model_config_id = req_snapshot.get("model_config_id")
    if session is None or not model_config_id:
        return None
    try:
        config = crud.get_model_config(session, int(model_config_id))
    except (TypeError, ValueError):
        return None
    if config is None:
        return None
    return build_pricing(
        input_per_mtok=config.price_input_per_mtok,
        output_per_mtok=config.price_output_per_mtok,
        per_image=config.price_per_image,
        currency=app_settings_service.get_ui_settings(session)["cost_currency"],
    )


def _generation_usage(gen: Any) -> dict[str, Any] | None:
    """Return token usage (and cost, when prices are configured) for a finished generation.

    Locally assembled animation covers (``role == "animation"``) are excluded so
    re-encoding never adds image charges; agentic runs sum usage across each
    separately generated item/frame.
    """
    generated_assets = [
        asset
        for asset in (gen.assets or [])
        if (asset.meta_json if isinstance(asset.meta_json, dict) else {}).get("role") != "animation"
    ]
    if not generated_assets:
        return None
    pricing = _generation_pricing(gen)
    req_snapshot = gen.request_snapshot_json or {}
    if req_snapshot.get("is_agentic"):
        per_item = [
            compute_usage(
                (asset.meta_json if isinstance(asset.meta_json, dict) else {}).get("raw_meta"),
                pricing,
                image_count=1,
            )
            for asset in generated_assets
        ]
        return sum_usage(per_item)
    raw_meta: dict[str, Any] | None = None
    for asset in generated_assets:
        meta = asset.meta_json if isinstance(asset.meta_json, dict) else {}
        if isinstance(meta.get("raw_meta"), dict):
            raw_meta = meta["raw_meta"]
            break
    return compute_usage(raw_meta, pricing, image_count=len(generated_assets))


def _utc(value: datetime | None) -> datetime | None:
    """Return *value* as an aware UTC datetime (SQLite drops tzinfo on read)."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _duration_seconds(gen: Any) -> float | None:
    created = _utc(gen.created_at)
    finished = _utc(gen.finished_at)
    if not created or not finished:
        return None
    return max(0.0, round((finished - created).total_seconds(), 1))


def serialize_generation(gen: Any, session_token: str | None = None) -> dict[str, Any]:
    """Serialize a Generation row for the generation feed, job polling and queue views."""
    from app.api.assets import serialize_asset

    req_snapshot = gen.request_snapshot_json or {}
    token = session_token
    if token is None:
        token = req_snapshot.get("chat_session_id") or req_snapshot.get("conversation", "")
    return {
        "id": gen.id,
        "status": gen.status,
        "progress": _generation_progress(gen.status, req_snapshot),
        "error_message": gen.error,
        "prompt": gen.prompt_user or gen.prompt_final or "",
        "negative_prompt": req_snapshot.get("negative_prompt", ""),
        "session_token": token,
        "created_at": _utc(gen.created_at).isoformat() if gen.created_at else "",
        "completed_at": _utc(gen.finished_at).isoformat() if gen.finished_at else None,
        "duration_seconds": _duration_seconds(gen),
        "model_name": req_snapshot.get("model_name") or gen.model,
        "provider": gen.provider,
        "profile_name": gen.profile_name,
        "aspect_ratio": req_snapshot.get("aspect_ratio", "1:1"),
        "resolution": req_snapshot.get("resolution", "1K"),
        "output_format": req_snapshot.get("output_format") or "png",
        "seed": req_snapshot.get("seed"),
        "n_images": req_snapshot.get("n_images"),
        "usage": _generation_usage(gen),
        "assets": [serialize_asset(a, gen) for a in gen.assets] if gen.assets else [],
        "is_agentic": bool(req_snapshot.get("is_agentic")),
        "agentic_step": req_snapshot.get("agentic_step"),
        "edit_error": req_snapshot.get("edit_error"),
        "agentic_kind": req_snapshot.get("agentic_kind") or ("set" if req_snapshot.get("is_agentic") else None),
        "animation": req_snapshot.get("animation"),
        "agentic_plan": req_snapshot.get("agentic_plan"),
        "total_planned": req_snapshot.get("total_planned"),
        "current_item_index": req_snapshot.get("current_item_index"),
        "current_item_title": req_snapshot.get("current_item_title"),
        "stack_id": req_snapshot.get("stack_id"),
    }


@router.get("/jobs/{generation_id}/status")
def get_job_status(
    generation_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Get the current status, progress, usage and assets for a generation job."""
    gen = crud.get_generation(session, generation_id)
    if not gen:
        raise HTTPException(status_code=404, detail="Generation job not found")
    return serialize_generation(gen)


@router.get("/jobs/status")
def get_jobs_status(
    ids: str = "",
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Return the status of several jobs at once (``ids`` is a comma-separated list).

    Unknown ids are reported in ``missing`` so the client can stop polling them.
    """
    parsed: list[int] = []
    for part in ids.split(","):
        part = part.strip()
        if part.isdigit():
            parsed.append(int(part))
    parsed = list(dict.fromkeys(parsed))[:50]
    jobs: list[dict[str, Any]] = []
    missing: list[int] = []
    for generation_id in parsed:
        gen = crud.get_generation(session, generation_id)
        if gen is None:
            missing.append(generation_id)
        else:
            jobs.append(serialize_generation(gen))
    return {"jobs": jobs, "missing": missing}


def serialize_queue_item(gen: Any) -> dict[str, Any]:
    """Serialize a Generation model for the queue overview."""
    return serialize_generation(gen)


@router.get("/jobs/queue")
def get_queue(session: Session = Depends(get_session)) -> dict[str, Any]:
    """Return active and recent generation jobs in the queue."""
    items = crud.list_queue_generations(session, limit=30)
    active = [serialize_queue_item(g) for g in items if g.status in {"queued", "running"}]
    recent = [serialize_queue_item(g) for g in items if g.status not in {"queued", "running"}]
    return {
        "active": active,
        "recent": recent,
        "total_active": len(active),
    }


@router.post("/jobs/{generation_id}/cancel")
def cancel_job(
    generation_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Cancel a queued or running generation job."""
    gen = generation_service.cancel_generation(session, generation_id)
    if not gen:
        raise HTTPException(status_code=404, detail="Generation job not found")
    return {
        "success": True,
        "job_id": gen.id,
        "status": gen.status,
    }


@router.delete("/jobs/{generation_id}")
@router.delete("/generations/{generation_id}")
def delete_generation(
    generation_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Delete a generation job, its assets, and associated files.

    Cancels the job first if it is still queued or running, then removes
    the generation record and any on-disk files.
    """
    generation = crud.get_generation(session, generation_id)
    if not generation:
        return {"success": True, "job_id": generation_id, "message": "Generation not found or already deleted."}

    if generation.status in {"queued", "running"}:
        generation_service.cancel_generation(session, generation_id)

    deleted = generation_service.delete_generation(session, generation_id)
    return {
        "success": deleted,
        "job_id": generation_id,
    }


@router.post("/jobs/{generation_id}/retry")
def retry_job(
    generation_id: int,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Clone a failed or cancelled generation job and enqueue it for processing."""
    source = crud.get_generation(session, generation_id)
    if not source:
        raise HTTPException(status_code=404, detail="Generation job not found")

    new_gen = generation_service.create_generation_from_snapshot(session, source)
    generation_service.enqueue(background_tasks, new_gen.id)
    req_snapshot = new_gen.request_snapshot_json or {}
    session_token = req_snapshot.get("chat_session_id") or req_snapshot.get("conversation", "")

    return {
        "job_id": new_gen.id,
        "status": new_gen.status,
        "session_token": session_token,
    }


def _raise_edit_error(exc: AnimationEditError) -> None:
    """Translate an ``AnimationEditError`` into the matching HTTP error."""
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.delete("/jobs/{generation_id}/frames/{asset_id}")
async def remove_animation_frame(
    generation_id: int,
    asset_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Remove one frame of a finished agentic animation and re-assemble the GIF/WebP.

    Returns the updated generation.
    """
    try:
        generation = await generation_service.remove_animation_frame(session, generation_id, asset_id)
    except AnimationEditError as exc:
        _raise_edit_error(exc)
    return serialize_generation(generation)


@router.put("/jobs/{generation_id}/frames")
async def update_animation_frames(
    generation_id: int,
    payload: dict[str, Any],
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Reorder frames, toggle disabled frames, and/or change frame durations, then rebuild.

    Body: ``{"frames": [{"id": <id>, "duration_ms": <int|null>, "disabled": <bool>}], "output": "gif"|"webp", "frame_ms": <int|null>}``
    listing every frame once in the new order. Disabled frames stay in the set but are
    excluded from the assembled GIF/WebP.
    """
    frames = payload.get("frames") if isinstance(payload, dict) else None
    if not isinstance(frames, list) or not all(isinstance(item, dict) for item in frames):
        raise HTTPException(status_code=400, detail="frames must be a list of {id, duration_ms} objects.")
    raw_output = payload.get("output") if isinstance(payload, dict) else None
    output = str(raw_output).strip().lower() if raw_output not in (None, "") else None
    raw_frame_ms = payload.get("frame_ms") if isinstance(payload, dict) else None
    frame_ms: int | None = None
    if raw_frame_ms not in (None, ""):
        if isinstance(raw_frame_ms, bool):
            raise HTTPException(status_code=400, detail="frame_ms must be a number.")
        try:
            frame_ms = int(raw_frame_ms)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="frame_ms must be a number.") from exc
        if not 20 <= frame_ms <= 10_000:
            raise HTTPException(status_code=400, detail="frame_ms must be between 20 and 10000.")
    try:
        generation = await generation_service.update_animation_frames(
            session, generation_id, frames, output=output, frame_ms=frame_ms
        )
    except AnimationEditError as exc:
        _raise_edit_error(exc)
    return serialize_generation(generation)


@router.post("/jobs/{generation_id}/frames/{asset_id}/regenerate")
def regenerate_animation_frame(
    generation_id: int,
    asset_id: int,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Regenerate one frame of a finished agentic animation in the background.

    The generation switches to ``running`` (step ``regenerating``) until the new
    frame is stored and the animation is re-assembled; poll the job status.
    """
    try:
        generation = generation_service.start_frame_regeneration(session, background_tasks, generation_id, asset_id)
    except AnimationEditError as exc:
        _raise_edit_error(exc)
    return serialize_generation(generation)


@router.post("/jobs/{generation_id}/animation/rebuild")
async def rebuild_animation(
    generation_id: int,
    payload: dict[str, Any] | None = None,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Re-assemble the GIF/WebP of a finished agentic animation from its current frames."""
    raw_output = payload.get("output") if isinstance(payload, dict) else None
    output = str(raw_output).strip().lower() if raw_output not in (None, "") else None
    try:
        generation = generation_service.editable_animation(session, generation_id)
        await generation_service.rebuild_animation(session, generation, output=output)
    except AnimationEditError as exc:
        _raise_edit_error(exc)
    session.refresh(generation)
    return serialize_generation(generation)


@router.post("/enhance-prompt")
async def api_enhance_prompt(
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """AI Prompt Enhancement endpoint."""
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        payload = await request.json()
        prompt = payload.get("prompt", "").strip()
        llm_model = payload.get("llm_model", "gemini-2.5-flash")
    else:
        form = await request.form()
        prompt = str(form.get("prompt", "")).strip()
        llm_model = str(form.get("llm_model", "gemini-2.5-flash"))

    if not prompt:
        raise HTTPException(status_code=400, detail="Prompt is required")

    try:
        enhanced = await enhancement_service.enhance_prompt(
            session=session,
            prompt=prompt,
            model_identifier=llm_model,
        )
        return {
            "enhanced_prompt": enhanced,
        }
    except Exception:
        # Graceful fallback enhancement if provider key is not yet set
        enhanced_fallback = f"{prompt}, highly detailed, cinematic lighting, masterpiece, 8k resolution"
        return {
            "enhanced_prompt": enhanced_fallback,
        }


@router.get("/llm-models")
def list_llm_models() -> list[dict[str, Any]]:
    """Return available LLM reasoning and prompt planning models."""
    return enhancement_service.list_available_llm_models()


@router.get("/upscale-models")
def list_upscale_models(
    session: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    """Return list of all available upscale models for overrides and upscaling dialogs."""
    results: list[dict[str, Any]] = [
        {"value": "__none__", "label": "No upscaling"},
        {"value": "fal", "label": "FAL.ai Standard"},
    ]
    # Enabled Topaz/FAL models
    topaz_models = crud.list_topaz_upscale_models(session, enabled_only=True)
    for m in topaz_models:
        results.append({
            "value": f"falm:{m.id}",
            "label": f"{m.name} (FAL)",
            "id": m.id,
            "name": m.name,
            "model_identifier": m.model_identifier,
            "is_default": bool(getattr(m, "is_default", False)),
        })
    # Local models
    local_models = upscale_service.list_available_models()
    if local_models:
        for m in local_models:
            results.append({
                "value": f"local:{m}",
                "label": f"{m} (Local)",
            })
    else:
        results.append({
            "value": "local:RealESRGAN_x4plus",
            "label": "Real-ESRGAN x4plus (Local)",
        })
    return results

