from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass

from app.config import Settings
from app.providers.base import (
    EndpointConfig,
    ProviderAdapter,
    ProviderError,
    ProviderGenerationRequest,
    ProviderGenerationResult,
    ProviderRateLimitError,
    ProviderServiceUnavailableError,
)
from app.providers.bfl_adapter import BFLAdapter
from app.providers.byteplus_adapter import BytePlusAdapter
from app.providers.comfyui_adapter import ComfyUIAdapter
from app.providers.fal_adapter import FalAdapter
from app.providers.google_adapter import GoogleAdapter
from app.providers.ideogram_adapter import IdeogramAdapter
from app.providers.minimax_adapter import MiniMaxAdapter
from app.providers.openai_adapter import OpenAIAdapter
from app.providers.openai_compatible_adapter import OpenAICompatibleAdapter
from app.providers.openrouter_adapter import OpenRouterAdapter
from app.providers.replicate_adapter import ReplicateAdapter
from app.providers.seedance_adapter import SeedanceAdapter
from app.providers.stability_adapter import StabilityAdapter
from app.providers.stub_adapter import StubAdapter
from app.providers.together_adapter import TogetherAdapter
from app.providers.xai_adapter import XAIAdapter
from app.services.model_config_service import ModelConfigService


@dataclass
class ProviderPolicy:
    """Concurrency and retry settings applied to a specific provider's executor."""

    max_concurrent: int
    min_interval_ms: int
    retry_max_attempts: int
    retry_base_delay_ms: int
    retry_max_delay_ms: int


class ProviderExecutor:
    """Enforces concurrency limits, request spacing, and exponential-backoff retries for a provider."""

    def __init__(self, policy: ProviderPolicy) -> None:
        self._policy = policy
        self._semaphore = asyncio.Semaphore(max(1, policy.max_concurrent))
        self._spacing_lock = asyncio.Lock()
        self._last_started_at = 0.0

    async def _wait_for_spacing(self) -> None:
        min_interval_s = max(0, self._policy.min_interval_ms) / 1000
        if min_interval_s == 0:
            return
        async with self._spacing_lock:
            now = time.monotonic()
            wait = (self._last_started_at + min_interval_s) - now
            if wait > 0:
                await asyncio.sleep(wait)
                now = time.monotonic()
            self._last_started_at = now

    async def run(self, func) -> ProviderGenerationResult:  # type: ignore[no-untyped-def]
        """Execute *func* under the semaphore and spacing lock, retrying on rate-limit errors."""
        attempts = max(1, self._policy.retry_max_attempts)
        for attempt in range(1, attempts + 1):
            try:
                async with self._semaphore:
                    await self._wait_for_spacing()
                    return await func()
            except (ProviderRateLimitError, ProviderServiceUnavailableError):
                if attempt >= attempts:
                    raise

                base_delay = max(1, self._policy.retry_base_delay_ms)
                raw_delay = base_delay * (2 ** (attempt - 1))
                bounded_delay = min(
                    raw_delay, max(base_delay, self._policy.retry_max_delay_ms)
                )
                jitter = random.uniform(0.8, 1.25)
                await asyncio.sleep((bounded_delay / 1000) * jitter)
            except ProviderError:
                raise

        raise RuntimeError("Unreachable retry loop branch")


class ProviderRegistry:
    """Registry that holds all provider adapters and dispatches generation requests through their executors."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._adapters: dict[str, ProviderAdapter] = {}
        self._executors: dict[str, ProviderExecutor] = {}
        self._register_defaults()

    def _register_defaults(self) -> None:
        self.register(StubAdapter())
        self.register(OpenAIAdapter())
        self.register(OpenRouterAdapter())
        self.register(GoogleAdapter())
        self.register(BFLAdapter())
        self.register(FalAdapter())
        self.register(MiniMaxAdapter())
        self.register(StabilityAdapter())
        self.register(ReplicateAdapter())
        self.register(TogetherAdapter())
        self.register(XAIAdapter())
        self.register(IdeogramAdapter())
        self.register(BytePlusAdapter())
        self.register(SeedanceAdapter())
        # Endpoint-based adapters: base URL/key come from a custom endpoint per model.
        self.register(OpenAICompatibleAdapter())
        self.register(ComfyUIAdapter())

    def register(self, adapter: ProviderAdapter) -> None:
        """Register *adapter* under its ``name`` attribute, replacing any existing entry."""
        self._adapters[adapter.name] = adapter

    def provider_names(self) -> list[str]:
        """Return a sorted list of all registered provider names."""
        return sorted(self._adapters.keys())

    def provider_meta(self) -> dict[str, dict[str, str]]:
        """Return a dict mapping each provider name to its display_name and homepage_url."""
        return {
            name: {
                "display_name": adapter.display_name,
                "homepage_url": adapter.homepage_url,
            }
            for name, adapter in self._adapters.items()
        }

    def provider_media_types(self) -> dict[str, list[str]]:
        """Return a dict mapping each provider name to the media kinds it can produce."""
        return {
            name: list(getattr(adapter, "media_types", ("image",)))
            for name, adapter in self._adapters.items()
        }

    def get(self, provider: str) -> ProviderAdapter:
        """Return the adapter for *provider*, raising ``ProviderError`` if unknown."""
        adapter = self._adapters.get(provider)
        if not adapter:
            raise ProviderError(f"Unknown provider: {provider}")
        return adapter

    def media_type_for(self, provider: str, model: str) -> str:
        """Return the media type (``"image"`` or ``"video"``) a model produces.

        Unknown providers degrade to ``"image"`` so that stale model configs never
        break the studio listing.
        """
        adapter = self._adapters.get(provider)
        if adapter is None:
            return "image"
        try:
            return "video" if adapter.media_type_for_model(model) == "video" else "image"
        except Exception:  # pragma: no cover - defensive against third-party adapters
            return "image"

    def supports_image_input(self, provider: str, model: str, explicit: bool | None = None) -> bool:
        """Return whether a model accepts reference images (edit / image-to-image).

        An explicit admin setting (*explicit*) wins; otherwise the adapter's
        model-name heuristic decides. Unknown providers report ``False``.
        """
        if explicit is not None:
            return bool(explicit)
        adapter = self._adapters.get(provider)
        if adapter is None:
            return False
        try:
            return bool(adapter.supports_image_input_for_model(model))
        except Exception:  # pragma: no cover - defensive against third-party adapters
            return False

    def supports_svg_output(self, provider: str, model: str) -> bool:
        """Return whether *model* on *provider* supports native SVG vector output."""
        adapter = self._adapters.get(provider)
        if adapter is None:
            return False
        try:
            return bool(adapter.supports_svg_output_for_model(model))
        except Exception:  # pragma: no cover - defensive against third-party adapters
            return False

    def capabilities_for(self, provider: str, model: str, explicit_image_input: bool | None = None) -> list[str]:
        """Return the capability list of a model config (media type plus ``image_input`` and ``svg_output``)."""
        media_type = self.media_type_for(provider, model)
        capabilities = [media_type]
        if self.supports_image_input(provider, model, explicit_image_input):
            capabilities.append("image_input")
        if media_type == "image" and self.supports_svg_output(provider, model):
            capabilities.append("svg_output")
        return capabilities

    def _build_policy(self, provider: str) -> ProviderPolicy:
        defaults = self._settings
        return ProviderPolicy(
            max_concurrent=int(
                getattr(
                    defaults,
                    f"provider_{provider}_max_concurrent",
                    defaults.provider_default_max_concurrent,
                )
            ),
            min_interval_ms=int(
                getattr(
                    defaults,
                    f"provider_{provider}_min_interval_ms",
                    defaults.provider_default_min_interval_ms,
                )
            ),
            retry_max_attempts=int(defaults.provider_default_retry_max_attempts),
            retry_base_delay_ms=int(defaults.provider_default_retry_base_delay_ms),
            retry_max_delay_ms=int(defaults.provider_default_retry_max_delay_ms),
        )

    def _executor_for(self, provider: str, endpoint: EndpointConfig | None = None) -> ProviderExecutor:
        """Return the executor for *provider*; custom endpoints get one executor each."""
        key = f"{provider}:{endpoint.id}" if endpoint is not None else provider
        existing = self._executors.get(key)
        if existing:
            return existing
        policy = self._build_policy(provider)
        executor = ProviderExecutor(policy)
        self._executors[key] = executor
        return executor

    async def generate(
        self, provider: str, request: ProviderGenerationRequest
    ) -> ProviderGenerationResult:
        """Dispatch *request* to the named *provider* via its executor and return the result."""
        adapter = self.get(provider)
        settings = self._settings_for_provider(provider, request.api_key)
        executor = self._executor_for(provider, request.endpoint)
        return await executor.run(lambda: adapter.generate(request, settings))

    async def list_endpoint_models(self, endpoint: EndpointConfig) -> list[str]:
        """Return sorted, deduplicated model IDs offered by a custom *endpoint*."""
        adapter = self.get(endpoint.kind)
        models = await adapter.list_endpoint_models(endpoint, self._settings)
        normalized = [str(item).strip() for item in models if str(item).strip()]
        return sorted(set(normalized))

    async def list_models(self, provider: str, api_key: str | None = None) -> list[str]:
        """Return sorted, deduplicated model IDs available from *provider*.

        When ``api_key`` is provided it overrides the default key for the
        provider (used by the admin model-discovery dialog).
        """
        adapter = self.get(provider)
        models = await adapter.list_models(
            self._settings_for_provider(provider, api_key)
        )
        normalized = [str(item).strip() for item in models if str(item).strip()]
        return sorted(set(normalized))

    async def list_reasoning_models(self, provider: str, api_key: str | None = None) -> list[str]:
        """Return sorted, deduplicated LLM/reasoning model IDs available from *provider*."""
        provider_name = provider.strip().lower()
        if provider_name in {"openai", "openrouter", "google"}:
            adapter = self.get(provider_name)
            if isinstance(adapter, (OpenAIAdapter, OpenRouterAdapter, GoogleAdapter)):
                models = await adapter.list_models(
                    self._settings_for_provider(provider_name, api_key),
                    image_only=False,
                )
                normalized = [str(item).strip() for item in models if str(item).strip()]
                return sorted(set(normalized))
        return await self.list_models(provider_name, api_key=api_key)

    async def test_connection(
        self,
        provider: str,
        model: str,
        api_key: str | None = None,
    ) -> ProviderGenerationResult:
        """Run a tiny generation request to verify the provider connection.

        Produces a single 1024x1024 PNG used purely for the admin test button.
        Uses the supplied ``api_key`` (inline) when provided; otherwise the
        registry falls back to the provider's default key resolution.
        """
        adapter = self.get(provider)
        request = ProviderGenerationRequest(
            prompt="a dog in the meadow",
            width=1024,
            height=1024,
            n_images=1,
            seed=0,
            output_format="png",
            model=model,
            api_key=api_key,
        )
        settings = self._settings_for_provider(provider, api_key)
        return await adapter.generate(request, settings)

    def _settings_for_provider(self, provider: str, api_key: str | None) -> Settings:
        if not api_key:
            return self._settings

        attr = ModelConfigService.PROVIDER_API_KEY_ATTR.get(provider)
        if not attr:
            return self._settings
        return self._settings.model_copy(update={attr: api_key})
