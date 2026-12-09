from __future__ import annotations

import base64
from io import BytesIO
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from PIL import Image

from app.config import Settings
from app.providers.base import ProviderGenerationRequest, ProviderServiceUnavailableError
from app.providers.google_adapter import GoogleAdapter
from app.providers.openrouter_adapter import OpenRouterAdapter

SAMPLE_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="720" viewBox="0 0 1280 720">'
    '<g id="bg"><rect width="1280" height="720" fill="#101820"/></g>'
    '<text x="64" y="120" fill="#ffffff">Nano Banana 3</text>'
    "</svg>"
)


def _png_bytes(width: int = 24, height: int = 16) -> bytes:
    image = Image.new("RGB", (width, height), color=(20, 140, 220))
    buf = BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _json_response(method: str, url: str, status: int, payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(status, json=payload, request=httpx.Request(method, url))


@pytest.mark.asyncio
async def test_google_list_models_classifies_nano_banana_3_as_image_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = args, kwargs

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def get(self, url: str, headers: dict | None = None, params: dict | None = None) -> httpx.Response:
            _ = headers, params
            return _json_response(
                "GET",
                url,
                200,
                {
                    "models": [
                        {
                            "name": "models/gemini-nano-banana-3",
                            "supportedGenerationMethods": ["generateContent"],
                        },
                        {
                            "name": "models/gemini-2.5-flash",
                            "supportedGenerationMethods": ["generateContent"],
                        },
                    ]
                },
            )

    monkeypatch.setattr("app.providers.google_adapter.httpx.AsyncClient", FakeAsyncClient)
    adapter = GoogleAdapter()
    settings = Settings(google_api_key="google-key", google_base_url="https://google.test/v1beta")

    image_models = await adapter.list_models(settings, image_only=True)
    reasoning_models = await adapter.list_models(settings, image_only=False)

    assert "gemini-nano-banana-3" in image_models
    assert "gemini-2.5-flash" not in image_models
    assert "gemini-2.5-flash" in reasoning_models
    assert "gemini-nano-banana-3" not in reasoning_models


@pytest.mark.asyncio
async def test_google_nano_banana_3_4k_skips_thought_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    thought_b64 = base64.b64encode(_png_bytes(8, 8)).decode("ascii")
    final_b64 = base64.b64encode(_png_bytes(64, 32)).decode("ascii")

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = args, kwargs

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def post(
            self,
            url: str,
            headers: dict | None = None,
            params: dict | None = None,
            json: dict | None = None,
        ) -> httpx.Response:
            calls.append({"url": url, "headers": headers, "params": params, "json": json})
            return _json_response(
                "POST",
                url,
                200,
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "thought": True,
                                        "inlineData": {"mimeType": "image/png", "data": thought_b64},
                                    },
                                    {
                                        "inlineData": {"mimeType": "image/png", "data": final_b64},
                                    },
                                ]
                            }
                        }
                    ]
                },
            )

    monkeypatch.setattr("app.providers.google_adapter.httpx.AsyncClient", FakeAsyncClient)
    adapter = GoogleAdapter()
    settings = Settings(google_api_key="google-key", google_base_url="https://google.test/v1beta")
    request = ProviderGenerationRequest(
        prompt="Ultra detailed futuristic skyline",
        width=None,
        height=None,
        n_images=1,
        seed=None,
        output_format="png",
        model="gemini-nano-banana-3",
        aspect_ratio="21:9",
        params={"image_config": {"image_size": "4k"}},
    )

    result = await adapter.generate(request, settings)

    assert len(calls) == 1
    gen_cfg = calls[0]["json"]["generationConfig"]
    assert "responseMimeType" not in gen_cfg
    assert gen_cfg["imageConfig"] == {"imageSize": "4K", "aspectRatio": "21:9"}
    assert len(result.images) == 1
    assert result.images[0].width == 64
    assert result.images[0].height == 32


@pytest.mark.asyncio
async def test_google_nano_banana_3_svg_layering_prefers_svg_over_png_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    svg_b64 = base64.b64encode(SAMPLE_SVG.encode("utf-8")).decode("ascii")
    png_b64 = base64.b64encode(_png_bytes(40, 20)).decode("ascii")

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = args, kwargs

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def post(
            self,
            url: str,
            headers: dict | None = None,
            params: dict | None = None,
            json: dict | None = None,
        ) -> httpx.Response:
            calls.append({"url": url, "json": json})
            return _json_response(
                "POST",
                url,
                200,
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"inlineData": {"mimeType": "image/png", "data": png_b64}},
                                    {"inlineData": {"mimeType": "image/svg+xml", "data": svg_b64}},
                                ]
                            }
                        }
                    ]
                },
            )

    monkeypatch.setattr("app.providers.google_adapter.httpx.AsyncClient", FakeAsyncClient)
    adapter = GoogleAdapter()
    settings = Settings(google_api_key="google-key", google_base_url="https://google.test/v1beta")
    request = ProviderGenerationRequest(
        prompt="Layered vector logo",
        width=1024,
        height=1024,
        n_images=1,
        seed=None,
        output_format="svg",
        model="gemini-nano-banana-3",
        aspect_ratio="16:9",
        params={"image_config": {"image_size": "2K"}},
    )

    result = await adapter.generate(request, settings)

    gen_cfg = calls[0]["json"]["generationConfig"]
    assert "responseMimeType" not in gen_cfg
    assert gen_cfg["imageConfig"]["task"] == "SVG_LAYERING"
    assert gen_cfg["imageConfig"]["aspectRatio"] == "16:9"
    assert gen_cfg["imageConfig"]["imageSize"] == "2K"
    assert len(result.images) == 1
    assert result.images[0].mime == "image/svg+xml"
    assert result.images[0].width == 1280
    assert result.images[0].height == 720
    assert result.images[0].data == SAMPLE_SVG.encode("utf-8")


@pytest.mark.asyncio
async def test_google_nano_banana_3_svg_extracts_inline_text_svg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = args, kwargs

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            _ = kwargs
            return _json_response(
                "POST",
                url,
                200,
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"text": f"Here is the SVG:\n```svg\n{SAMPLE_SVG}\n```"}
                                ]
                            }
                        }
                    ]
                },
            )

    monkeypatch.setattr("app.providers.google_adapter.httpx.AsyncClient", FakeAsyncClient)
    adapter = GoogleAdapter()
    settings = Settings(google_api_key="google-key", google_base_url="https://google.test/v1beta")
    request = ProviderGenerationRequest(
        prompt="Vector badge",
        width=512,
        height=512,
        n_images=1,
        seed=None,
        output_format="svg",
        model="gemini-nano-banana-3",
    )

    result = await adapter.generate(request, settings)

    assert len(result.images) == 1
    assert result.images[0].mime == "image/svg+xml"
    assert result.images[0].width == 1280
    assert result.images[0].height == 720


@pytest.mark.asyncio
async def test_openrouter_nano_banana_3_4k_and_extended_aspect_ratio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    png_b64 = base64.b64encode(_png_bytes(16, 64)).decode("ascii")

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = args, kwargs

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def post(self, url: str, headers: dict | None = None, json: dict | None = None) -> httpx.Response:
            calls.append({"url": url, "headers": headers, "json": json})
            return _json_response(
                "POST",
                url,
                200,
                {
                    "id": "or-nb3-1",
                    "model": "google/gemini-nano-banana-3",
                    "choices": [
                        {
                            "message": {
                                "images": [
                                    {"image_url": {"url": f"data:image/png;base64,{png_b64}"}}
                                ]
                            }
                        }
                    ],
                },
            )

    monkeypatch.setattr("app.providers.openrouter_adapter.httpx.AsyncClient", FakeAsyncClient)
    adapter = OpenRouterAdapter()
    settings = Settings(
        app_name="Lumigen",
        openrouter_api_key="or-key",
        openrouter_base_url="https://openrouter.test/api/v1",
    )
    request = ProviderGenerationRequest(
        prompt="Tall architectural poster",
        width=1024,
        height=1024,
        n_images=1,
        seed=None,
        output_format="png",
        model="google/gemini-nano-banana-3",
        aspect_ratio="1:4",
        params={"image_config": {"image_size": "4k"}},
    )

    result = await adapter.generate(request, settings)

    assert len(calls) == 1
    payload = calls[0]["json"]
    assert "size" not in payload
    assert payload["image_config"] == {"image_size": "4K", "aspect_ratio": "1:4"}
    assert len(result.images) == 1
    assert result.images[0].width == 16
    assert result.images[0].height == 64


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding_mode", ["base64_data_url", "utf8_data_url", "inline_markdown"])
async def test_openrouter_nano_banana_3_svg_variants_and_preview_filtering(
    monkeypatch: pytest.MonkeyPatch,
    encoding_mode: str,
) -> None:
    calls: list[dict[str, Any]] = []
    png_b64 = base64.b64encode(_png_bytes(40, 20)).decode("ascii")
    svg_b64 = base64.b64encode(SAMPLE_SVG.encode("utf-8")).decode("ascii")

    if encoding_mode == "base64_data_url":
        message: dict[str, Any] = {
            "images": [
                {"image_url": {"url": f"data:image/png;base64,{png_b64}"}},
                {"image_url": {"url": f"data:image/svg+xml;base64,{svg_b64}"}},
            ]
        }
    elif encoding_mode == "utf8_data_url":
        message = {
            "images": [
                {"image_url": {"url": f"data:image/svg+xml;utf8,{quote(SAMPLE_SVG)}"}},
            ]
        }
    else:
        message = {
            "content": f"Generated vector:\n```xml\n{SAMPLE_SVG}\n```",
        }

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = args, kwargs

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def post(self, url: str, headers: dict | None = None, json: dict | None = None) -> httpx.Response:
            calls.append({"url": url, "json": json})
            return _json_response(
                "POST",
                url,
                200,
                {
                    "id": "or-nb3-svg",
                    "model": "google/gemini-nano-banana-3",
                    "choices": [{"message": message}],
                },
            )

    monkeypatch.setattr("app.providers.openrouter_adapter.httpx.AsyncClient", FakeAsyncClient)
    adapter = OpenRouterAdapter()
    settings = Settings(
        app_name="Lumigen",
        openrouter_api_key="or-key",
        openrouter_base_url="https://openrouter.test/api/v1",
    )
    request = ProviderGenerationRequest(
        prompt="Vector infographic",
        width=800,
        height=600,
        n_images=1,
        seed=None,
        output_format="svg",
        model="google/gemini-nano-banana-3",
    )

    result = await adapter.generate(request, settings)

    assert calls[0]["json"]["output_format"] == "svg"
    assert calls[0]["json"]["image_config"]["task"] == "SVG_LAYERING"
    assert len(result.images) == 1
    assert result.images[0].mime == "image/svg+xml"
    assert result.images[0].width == 1280
    assert result.images[0].height == 720
    assert result.images[0].data == SAMPLE_SVG.encode("utf-8")


@pytest.mark.asyncio
async def test_openrouter_nano_banana_3_retries_when_task_or_output_format_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    svg_b64 = base64.b64encode(SAMPLE_SVG.encode("utf-8")).decode("ascii")

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = args, kwargs

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def post(self, url: str, headers: dict | None = None, json: dict | None = None) -> httpx.Response:
            _ = headers
            assert json is not None
            calls.append(dict(json))
            if isinstance(json.get("image_config"), dict) and "task" in json["image_config"]:
                return _json_response(
                    "POST",
                    url,
                    422,
                    {"error": {"message": "Extra inputs are not permitted: image_config.task"}},
                )
            return _json_response(
                "POST",
                url,
                200,
                {
                    "id": "or-retry-ok",
                    "choices": [
                        {
                            "message": {
                                "images": [{"image_url": {"url": f"data:image/svg+xml;base64,{svg_b64}"}}]
                            }
                        }
                    ],
                },
            )

    monkeypatch.setattr("app.providers.openrouter_adapter.httpx.AsyncClient", FakeAsyncClient)
    adapter = OpenRouterAdapter()
    settings = Settings(
        app_name="Lumigen",
        openrouter_api_key="or-key",
        openrouter_base_url="https://openrouter.test/api/v1",
    )
    request = ProviderGenerationRequest(
        prompt="Vector emblem",
        width=512,
        height=512,
        n_images=1,
        seed=None,
        output_format="svg",
        model="google/gemini-nano-banana-3",
        params={"image_config": {"aspect_ratio": "1:1", "image_size": "4K"}},
    )

    result = await adapter.generate(request, settings)

    assert len(calls) == 2
    assert calls[0]["image_config"] == {"aspect_ratio": "1:1", "image_size": "4K", "task": "SVG_LAYERING"}
    assert calls[1]["image_config"] == {"aspect_ratio": "1:1", "image_size": "4K"}
    assert len(result.images) == 1
    assert result.images[0].mime == "image/svg+xml"


def test_openrouter_build_images_payload_forwards_resolution_and_svg_format() -> None:
    adapter = OpenRouterAdapter()
    request = ProviderGenerationRequest(
        prompt="Vector icon",
        width=1024,
        height=1024,
        n_images=1,
        seed=None,
        output_format="svg",
        model="google/gemini-nano-banana-3",
        aspect_ratio="4:1",
        params={"image_config": {"image_size": "4k"}},
    )
    payload = adapter._build_images_payload(request)
    assert payload["aspect_ratio"] == "4:1"
    assert payload["resolution"] == "4K"
    assert payload["output_format"] == "svg"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: httpx.ConnectError("SSL verify failed"),
        lambda: httpx.ReadTimeout("timed out"),
    ],
)
async def test_list_models_network_and_timeout_errors_raise_service_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Any,
) -> None:
    class FailingAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = args, kwargs

        async def __aenter__(self) -> FailingAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def get(self, *args: Any, **kwargs: Any) -> httpx.Response:
            _ = args, kwargs
            raise exc_factory()

    monkeypatch.setattr("app.providers.openrouter_adapter.httpx.AsyncClient", FailingAsyncClient)
    monkeypatch.setattr("app.providers.google_adapter.httpx.AsyncClient", FailingAsyncClient)

    or_adapter = OpenRouterAdapter()
    with pytest.raises(ProviderServiceUnavailableError):
        await or_adapter.list_models(Settings(openrouter_api_key="or-key"))

    g_adapter = GoogleAdapter()
    with pytest.raises(ProviderServiceUnavailableError):
        await g_adapter.list_models(Settings(google_api_key="g-key"))
