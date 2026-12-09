from __future__ import annotations

import base64
import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from itsdangerous import TimestampSigner
from starlette.responses import Response


def test_parse_optional_int(app_module) -> None:
    assert app_module.parse_optional_int(None) is None
    assert app_module.parse_optional_int("  ") is None
    assert app_module.parse_optional_int("42") == 42
    with pytest.raises(ValueError):
        app_module.parse_optional_int("x")


def test_apply_openrouter_image_config_non_openrouter_removes_image_config_keys(app_module) -> None:
    payload = {
        "foo": "bar",
        "image_config": {
            "aspect_ratio": "16:9",
            "image_size": "2K",
            "keep": "yes",
        },
    }
    merged = app_module.apply_openrouter_image_config(
        params_json=payload,
        provider="openai",
        aspect_ratio="",
        image_size="",
    )

    assert merged["foo"] == "bar"
    assert merged["image_config"] == {"keep": "yes"}


def test_apply_openrouter_image_config_validates_and_sets_values(app_module) -> None:
    merged = app_module.apply_openrouter_image_config(
        params_json={"a": 1},
        provider="openrouter",
        aspect_ratio="16:9",
        image_size="2k",
    )
    assert merged["image_config"]["aspect_ratio"] == "16:9"
    assert merged["image_config"]["image_size"] == "2K"

    with pytest.raises(ValueError, match="aspect ratio"):
        app_module.apply_openrouter_image_config(
            params_json={},
            provider="openrouter",
            aspect_ratio="10:9",
            image_size="",
        )

    with pytest.raises(ValueError, match="image size"):
        app_module.apply_openrouter_image_config(
            params_json={},
            provider="openrouter",
            aspect_ratio="",
            image_size="8K",
        )

    for ratio in ("1:4", "4:1", "1:8", "8:1"):
        ext = app_module.apply_openrouter_image_config(
            params_json={},
            provider="openrouter",
            aspect_ratio=ratio,
            image_size="0.5k",
        )
        assert ext["image_config"]["aspect_ratio"] == ratio
        assert ext["image_config"]["image_size"] == "0.5K"

    google_cfg = app_module.apply_google_image_config(
        params_json={},
        provider="google",
        google_aspect_ratio="21:9",
        google_resolution="0.5K",
    )
    assert google_cfg["image_config"]["aspect_ratio"] == "21:9"
    assert google_cfg["image_config"]["image_size"] == "512"

    google_4k = app_module.apply_google_image_config(
        params_json={},
        provider="google",
        google_aspect_ratio="16:9",
        google_resolution="4k",
    )
    assert google_4k["image_config"]["image_size"] == "4K"


def test_apply_openrouter_image_config_allow_clear_behavior(app_module) -> None:
    merged = app_module.apply_openrouter_image_config(
        params_json={"image_config": {"aspect_ratio": "1:1", "image_size": "1K"}},
        provider="openrouter",
        aspect_ratio="",
        image_size="",
        allow_clear=False,
    )
    assert merged["image_config"]["aspect_ratio"] == "1:1"
    assert merged["image_config"]["image_size"] == "1K"


def test_normalizers_and_safe_gallery_return_to(app_module) -> None:
    assert app_module.normalize_thumb_size("sm") == "sm"
    assert app_module.normalize_thumb_size("bad") == "md"
    assert app_module.normalize_category_ids([3, 1, 1, -1, 0]) == [1, 3]

    assert app_module.safe_gallery_return_to("/gallery?page=2") == "/gallery?page=2"
    assert app_module.safe_gallery_return_to("https://evil.example") == "/gallery"

    assert app_module.normalize_admin_section("models") == "models"
    assert app_module.normalize_admin_section("nope") == "models"


def test_name_normalization_constraints(app_module) -> None:
    assert app_module.normalize_category_name("  Cat  ") == "Cat"
    assert app_module.normalize_profile_name("  P  ") == "P"
    assert app_module.normalize_model_config_name("  M  ") == "M"

    with pytest.raises(ValueError):
        app_module.normalize_category_name("")
    with pytest.raises(ValueError):
        app_module.normalize_profile_name(" " * 51)
    with pytest.raises(ValueError):
        app_module.normalize_model_config_name(" " * 51)


def test_generation_session_helpers(app_module) -> None:
    token_from_snapshot = app_module.generation_session_token(
        SimpleNamespace(
            request_snapshot_json={"chat_session_id": "session:abc"},
            profile_id=2,
            profile_name="Profile",
        )
    )
    assert token_from_snapshot == "session:abc"

    token_from_profile_id = app_module.generation_session_token(
        SimpleNamespace(
            request_snapshot_json={},
            profile_id=2,
            profile_name="Profile",
        )
    )
    assert token_from_profile_id == "profile:2"

    token_from_profile_name = app_module.generation_session_token(
        SimpleNamespace(
            request_snapshot_json={},
            profile_id=None,
            profile_name="Hello World",
        )
    )
    assert token_from_profile_name == "profile-name:hello-world"

    assert (
        app_module.generation_session_title(
            SimpleNamespace(request_snapshot_json={"chat_session_title": "  My Title  "})
        )
        == "My Title"
    )
    assert app_module.generation_chat_hidden(SimpleNamespace(request_snapshot_json={"chat_hidden": True})) is True
    assert app_module.generation_session_archived(SimpleNamespace(request_snapshot_json={"chat_archived": True})) is True
    assert app_module.generation_chat_deleted(SimpleNamespace(request_snapshot_json={"chat_deleted": True})) is True


def test_redirect_builders(app_module) -> None:
    response = app_module.generate_workspace_redirect(
        conversation="session:abc",
        workspace_view="unknown",
        error="oops",
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/?workspace_view=chat&conversation=session%3Aabc")
    assert "error=oops" in response.headers["location"]

    gallery_response = app_module.gallery_redirect(
        "/gallery?page=1",
        message="ok",
        error="warn",
    )
    assert gallery_response.status_code == 303
    assert "message=ok" in gallery_response.headers["location"]
    assert "error=warn" in gallery_response.headers["location"]

    admin_response = app_module.admin_redirect("categories", message="saved")
    assert admin_response.status_code == 303
    assert admin_response.headers["location"] == "/admin?section=categories&message=saved"


def test_format_session_helpers(app_module) -> None:
    now = datetime.now()
    assert app_module.format_session_timestamp(None) == ""
    assert app_module.format_session_timestamp(datetime.min) == ""
    assert app_module.format_session_timestamp(now).count(":") == 1

    age_today = app_module.format_session_age(now)
    assert age_today.endswith("h") or age_today == "0h"

    category_today = app_module.get_session_time_category(now)
    assert category_today == "today"

    assert app_module.get_session_time_category(now - timedelta(days=20)) == "last30days"
    assert app_module.get_session_time_category(now - timedelta(days=50)) == "last60days"
    assert app_module.get_session_time_category(now - timedelta(days=100)) == "last120days"
    assert app_module.get_session_time_category(now - timedelta(days=300)) == "lastyear"
    assert app_module.get_session_time_category(now - timedelta(days=500)) == "older"


def test_default_artbook_title_uses_bracketed_date(app_module) -> None:
    value = app_module.default_artbook_title(datetime(2026, 5, 31, 12, 0, 0))
    assert value == "Artbook [31.05.2026]"


def test_resolve_artbook_title_prefers_chat_session_title(app_module) -> None:
    chat_session = SimpleNamespace(
        chat_session_id="session:abc",
        title="My Cool Artbook",
        created_at=datetime(2026, 6, 1, 9, 0, 0),
    )
    fake_session = SimpleNamespace()
    monkey = pytest.MonkeyPatch()

    def fake_get_chat_session(_session, _token):
        return chat_session

    def fake_list_generations(_session, _token):
        return [
            SimpleNamespace(
                request_snapshot_json={"chat_session_title": "snapshot title"}
            )
        ]

    monkey.setattr(
        app_module.crud, "get_chat_session", fake_get_chat_session
    )
    monkey.setattr(
        app_module,
        "list_generations_for_session_token",
        fake_list_generations,
    )
    try:
        assert (
            app_module.resolve_artbook_title_for_token(fake_session, "session:abc")
            == "My Cool Artbook"
        )
    finally:
        monkey.undo()


def test_resolve_artbook_title_falls_back_to_snapshot_then_default(app_module) -> None:
    fake_session = SimpleNamespace()
    monkey = pytest.MonkeyPatch()

    monkey.setattr(
        app_module.crud,
        "get_chat_session",
        lambda _session, _token: SimpleNamespace(
            chat_session_id="session:abc",
            title=None,
            created_at=datetime(2026, 6, 1, 9, 0, 0),
        ),
    )
    monkey.setattr(
        app_module,
        "list_generations_for_session_token",
        lambda _session, _token: [
            SimpleNamespace(
                request_snapshot_json={"chat_session_title": "snapshot title"}
            )
        ],
    )
    try:
        assert (
            app_module.resolve_artbook_title_for_token(fake_session, "session:abc")
            == "snapshot title"
        )

        monkey.setattr(
            app_module,
            "list_generations_for_session_token",
            lambda _session, _token: [],
        )
        assert (
            app_module.resolve_artbook_title_for_token(fake_session, "session:abc")
            == "Artbook [01.06.2026]"
        )

        monkey.setattr(
            app_module.crud, "get_chat_session", lambda _session, _token: None
        )
        title = app_module.resolve_artbook_title_for_token(
            fake_session, "session:abc"
        )
        assert title.startswith("Artbook [")
    finally:
        monkey.undo()


def test_normalize_time_preset_supports_extended_values(app_module) -> None:
    assert app_module.normalize_time_preset("today") == "today"
    assert app_module.normalize_time_preset("last_60_days") == "last_60_days"
    assert app_module.normalize_time_preset("last_120_days") == "last_120_days"
    assert app_module.normalize_time_preset("last_year") == "last_year"
    assert app_module.normalize_time_preset("older") == "older"
    assert app_module.normalize_time_preset("nope") == "today"


def test_parse_proxy_trusted_hosts(app_module) -> None:
    assert app_module.parse_proxy_trusted_hosts("") == "127.0.0.1"
    assert app_module.parse_proxy_trusted_hosts("   ") == "127.0.0.1"
    assert app_module.parse_proxy_trusted_hosts("*") == "*"
    assert app_module.parse_proxy_trusted_hosts("127.0.0.1") == ["127.0.0.1"]
    assert app_module.parse_proxy_trusted_hosts("127.0.0.1, 10.0.0.1") == [
        "127.0.0.1",
        "10.0.0.1",
    ]


def _sign_session_payload(app_module, payload: dict, *, age_seconds: int = 0) -> str:
    """Sign a session payload with the app's secret key, optionally back-dated."""
    signer = TimestampSigner(str(app_module.settings.session_secret_key))
    raw = base64.b64encode(json.dumps(payload).encode("utf-8"))
    if age_seconds <= 0:
        return signer.sign(raw).decode("utf-8")

    fake_now = int(time.time()) - age_seconds
    with patch.object(type(signer), "get_timestamp", return_value=fake_now):
        return signer.sign(raw).decode("utf-8")


def test_session_cookie_age_seconds_returns_positive_age(app_module) -> None:
    payload = {"user_id": 1}
    raw_cookie = _sign_session_payload(app_module, payload, age_seconds=7200)
    age = app_module._session_cookie_age_seconds(raw_cookie)
    assert age is not None
    assert age > 7100


def test_session_cookie_age_seconds_returns_none_for_garbage(app_module) -> None:
    assert app_module._session_cookie_age_seconds("not-a-valid-cookie") is None
    assert app_module._session_cookie_age_seconds("a.b") is None


def test_maybe_roll_session_cookie_noop_when_fresh(app_module) -> None:
    raw_cookie = _sign_session_payload(app_module, {"user_id": 1})
    response = Response()
    app_module._maybe_roll_session_cookie(response, raw_cookie)
    assert not response.headers.getlist("set-cookie")


def test_maybe_roll_session_cookie_noop_when_none(app_module) -> None:
    response = Response()
    app_module._maybe_roll_session_cookie(response, None)
    assert not response.headers.getlist("set-cookie")


def test_maybe_roll_session_cookie_adds_set_cookie_when_stale(app_module) -> None:
    max_age = app_module.settings.session_max_age_seconds
    age = max(max_age // 4, 3600) + 100
    raw_cookie = _sign_session_payload(app_module, {"user_id": 1}, age_seconds=age)
    response = Response()
    app_module._maybe_roll_session_cookie(response, raw_cookie)
    cookies = response.headers.getlist("set-cookie")
    assert len(cookies) == 1
    assert cookies[0].startswith(f"{app_module.settings.session_cookie_name}=")


def test_maybe_roll_session_cookie_skips_when_session_middleware_already_set(app_module) -> None:
    """If SessionMiddleware already added a Set-Cookie, auth_guard must not clobber it."""
    max_age = app_module.settings.session_max_age_seconds
    age = max(max_age // 4, 3600) + 100
    raw_cookie = _sign_session_payload(app_module, {"user_id": 1}, age_seconds=age)
    response = Response()
    response.headers.append(
        "set-cookie",
        f"{app_module.settings.session_cookie_name}=already-set; path=/; httponly",
    )
    app_module._maybe_roll_session_cookie(response, raw_cookie)
    cookies = response.headers.getlist("set-cookie")
    assert len(cookies) == 1
    assert cookies[0].startswith(f"{app_module.settings.session_cookie_name}=already-set")
