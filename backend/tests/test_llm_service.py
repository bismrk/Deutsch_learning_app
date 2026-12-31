"""Unit tests for provider-agnostic LLMService with respx mocks (zero real network calls)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from pydantic import BaseModel, ConfigDict, Field

from app.config import Settings, get_settings
from app.core.llm_service import (
    ALLOWED_LLM_CALL_TYPES,
    DEFAULT_LLM_CALL_TYPE,
    DEFAULT_LLM_TIMEOUT_SECONDS,
    MAX_USAGE_MODEL_NAME_LENGTH,
    LLMAuthenticationError,
    LLMCallType,
    LLMConfigurationError,
    LLMError,
    LLMInvalidResponseError,
    LLMRequestError,
    LLMService,
    LLMUnavailableError,
    LLMUsageRecord,
    LLMUsageRecorder,
    _extract_usage_tokens,
)
from app.db.base import dispose_engine
from app.db.llm_usage import record_llm_usage

TEST_BASE_URL = "https://mock-llm-provider.test/v1"
TEST_ENDPOINT = f"{TEST_BASE_URL}/chat/completions"
TEST_API_KEY = "sk-test-secret-llm-api-key-987654321"
TEST_MODEL = "mock-chat-model"


class SampleNestedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    word_de: str
    rating: int = Field(ge=1, le=4)


class SampleStructuredOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grammar_score: int = Field(ge=0, le=100)
    summary_ua: str = Field(min_length=1)
    items: list[SampleNestedItem] = Field(min_length=1)


_OMIT_USAGE: Any = object()


def _chat_completion_response(
    content: str | None,
    *,
    model: str = TEST_MODEL,
    choices: list[dict[str, Any]] | None = None,
    usage: dict[str, Any] | None = _OMIT_USAGE,
) -> httpx.Response:
    if choices is None:
        choices = [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            },
        ]
    body: dict[str, Any] = {
        "id": "chatcmpl-test-001",
        "object": "chat.completion",
        "created": 1_777_000_000,
        "model": model,
        "choices": choices,
    }
    if usage is not _OMIT_USAGE:
        body["usage"] = usage
    return httpx.Response(200, json=body)


def _valid_payload_json() -> str:
    return json.dumps(
        {
            "grammar_score": 88,
            "summary_ua": "Гарна відповідь! Зверни увагу на порядок слів із weil.",
            "items": [
                {"word_de": "die Verspätung", "rating": 4},
                {"word_de": "das Treffen", "rating": 3},
            ],
        },
        ensure_ascii=False,
    )


def _build_service(
    *,
    base_url: str = TEST_BASE_URL,
    api_key: str | None = TEST_API_KEY,
    model: str = TEST_MODEL,
    timeout: float = DEFAULT_LLM_TIMEOUT_SECONDS,
    transport_max_attempts: int = 3,
    backoff_multiplier: float = 1.0,
    backoff_min_seconds: float = 1.0,
    backoff_max_seconds: float = 8.0,
    sleep_delays: list[float] | None = None,
    usage_recorder: LLMUsageRecorder | None = None,
) -> LLMService:
    settings = Settings(
        _env_file=None,
        llm_base_url=base_url,
        llm_api_key=api_key,
        llm_model=model,
        llm_timeout_seconds=timeout,
    )

    async def fake_sleep(seconds: float) -> None:
        if sleep_delays is not None:
            sleep_delays.append(seconds)

    return LLMService(
        settings=settings,
        transport_max_attempts=transport_max_attempts,
        backoff_multiplier=backoff_multiplier,
        backoff_min_seconds=backoff_min_seconds,
        backoff_max_seconds=backoff_max_seconds,
        sleep=fake_sleep,
        usage_recorder=usage_recorder,
    )


# ---------------------------------------------------------------------------
# Configuration, provider-agnosticism, and SDK defaults
# ---------------------------------------------------------------------------


def test_llm_service_module_has_no_hardcoded_deepseek_url() -> None:
    module_path = Path(__file__).resolve().parent.parent / "app" / "core" / "llm_service.py"
    source_lower = module_path.read_text(encoding="utf-8").lower()

    assert "api.deepseek.com" not in source_lower
    assert "deepseek" not in source_lower


def test_llm_service_uses_settings_defaults_timeout_20s_and_sdk_max_retries_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_BASE_URL", f"  {TEST_BASE_URL}  ")
    monkeypatch.setenv("LLM_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("LLM_MODEL", f"  {TEST_MODEL}  ")
    monkeypatch.delenv("LLM_TIMEOUT_SECONDS", raising=False)
    get_settings.cache_clear()

    try:
        service = LLMService()
        assert service.base_url == TEST_BASE_URL
        assert service.model == TEST_MODEL
        assert service.timeout == 20.0
        assert service.client is not None
        assert service.client.max_retries == 0
        assert service.client.timeout == 20.0
        assert str(service.client.base_url).rstrip("/") == TEST_BASE_URL
        assert TEST_API_KEY not in repr(service)
    finally:
        get_settings.cache_clear()


def test_settings_rejects_blank_llm_strings_and_invalid_timeout() -> None:
    from pydantic import ValidationError as PydanticValidationError

    with pytest.raises(PydanticValidationError):
        Settings(_env_file=None, llm_base_url="   ")
    with pytest.raises(PydanticValidationError):
        Settings(_env_file=None, llm_model="   ")
    with pytest.raises(PydanticValidationError):
        Settings(_env_file=None, llm_timeout_seconds=0)
    with pytest.raises(PydanticValidationError):
        Settings(_env_file=None, llm_timeout_seconds=-5.0)


@pytest.mark.parametrize(
    ("provider_url", "provider_model"),
    [
        ("https://api.openai.com/v1", "gpt-4o-mini"),
        ("https://openrouter.ai/api/v1", "google/gemini-2.5-flash"),
        ("https://custom-gateway.internal", "custom-local-llm"),
    ],
)
async def test_llm_service_switches_provider_via_settings_without_code_changes(
    provider_url: str,
    provider_model: str,
) -> None:
    expected_endpoint = f"{provider_url.rstrip('/')}/chat/completions"
    service = _build_service(
        base_url=provider_url,
        api_key=TEST_API_KEY,
        model=provider_model,
    )

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(expected_endpoint).mock(
            return_value=_chat_completion_response(_valid_payload_json(), model=provider_model),
        )

        async with service:
            result = await service.generate_structured(
                response_model=SampleStructuredOutput,
                system_prompt="Відповідай виключно у форматі JSON.",
                user_prompt="Перевір речення.",
                temperature=0.2,
                max_tokens=400,
            )

    assert route.call_count == 1
    request = route.calls[0].request
    assert request.headers["authorization"] == f"Bearer {TEST_API_KEY}"

    sent_body = json.loads(request.content.decode("utf-8"))
    assert sent_body["model"] == provider_model
    assert sent_body["response_format"] == {"type": "json_object"}
    assert sent_body["temperature"] == 0.2
    assert sent_body["max_tokens"] == 400
    assert sent_body["messages"] == [
        {"role": "system", "content": "Відповідай виключно у форматі JSON."},
        {"role": "user", "content": "Перевір речення."},
    ]
    assert result.grammar_score == 88
    assert result.items[0].word_de == "die Verspätung"
    assert "порядок слів" in result.summary_ua


async def test_generate_structured_accepts_explicit_messages_and_surrounding_whitespace() -> None:
    service = _build_service()

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(TEST_ENDPOINT).mock(
            return_value=_chat_completion_response(f"\n  {_valid_payload_json()}  \n"),
        )

        async with service:
            result = await service.generate_structured(
                response_model=SampleStructuredOutput,
                messages=[
                    {"role": "system", "content": "JSON only"},
                    {"role": "user", "content": "Evaluate answer"},
                ],
            )

    assert route.call_count == 1
    sent_body = json.loads(route.calls[0].request.content.decode("utf-8"))
    assert sent_body["model"] == TEST_MODEL
    assert sent_body["response_format"] == {"type": "json_object"}
    assert len(sent_body["messages"]) == 2
    assert result.grammar_score == 88


# ---------------------------------------------------------------------------
# Structured JSON validation and single automatic retry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_first_response",
    [
        _chat_completion_response("{not valid json"),
        _chat_completion_response('{"grammar_score": 88, "summary_ua":'),
        _chat_completion_response('```json\n{"grammar_score": 88}\n```'),
        _chat_completion_response(
            json.dumps(
                {
                    "grammar_score": 150,
                    "summary_ua": "ok",
                    "items": [{"word_de": "a", "rating": 3}],
                },
            ),
        ),
        _chat_completion_response(
            json.dumps(
                {
                    "grammar_score": 80,
                    "summary_ua": "ok",
                    "items": [{"word_de": "a", "rating": 3}],
                    "unexpected_extra": True,
                },
            ),
        ),
        _chat_completion_response(json.dumps({"grammar_score": 80})),
        _chat_completion_response("[]"),
        _chat_completion_response("null"),
        _chat_completion_response(""),
        _chat_completion_response("   \n\t  "),
        _chat_completion_response(None),
        _chat_completion_response(None, choices=[]),
        httpx.Response(
            200,
            text="<html>broken gateway</html>",
            headers={"content-type": "text/html"},
        ),
        httpx.Response(200, text="{broken", headers={"content-type": "application/json"}),
    ],
)
async def test_parse_or_validation_error_retries_once_and_succeeds_on_second_attempt(
    bad_first_response: httpx.Response,
) -> None:
    delays: list[float] = []
    service = _build_service(sleep_delays=delays)

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(TEST_ENDPOINT).mock(
            side_effect=[
                bad_first_response,
                _chat_completion_response(_valid_payload_json()),
            ],
        )

        async with service:
            result = await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="Generate JSON",
            )

    assert route.call_count == 2
    assert delays == []  # Parse retry must not trigger transport exponential backoff
    assert result.grammar_score == 88
    assert len(result.items) == 2


@pytest.mark.parametrize(
    "bad_response",
    [
        _chat_completion_response("plain text without json"),
        _chat_completion_response(
            json.dumps({"grammar_score": "invalid", "summary_ua": "", "items": []}),
        ),
        _chat_completion_response(""),
        _chat_completion_response(None),
        _chat_completion_response(None, choices=[]),
    ],
)
async def test_parse_or_validation_error_raises_invalid_response_after_two_failures(
    bad_response: httpx.Response,
) -> None:
    delays: list[float] = []
    service = _build_service(sleep_delays=delays)

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(TEST_ENDPOINT).mock(
            side_effect=[
                bad_response,
                bad_response,
                _chat_completion_response(_valid_payload_json()),  # Must NEVER be reached
            ],
        )

        async with service:
            with pytest.raises(LLMInvalidResponseError) as exc_info:
                await service.generate_structured(
                    response_model=SampleStructuredOutput,
                    user_prompt="Generate JSON",
                )

    assert route.call_count == 2
    assert delays == []
    assert TEST_API_KEY not in str(exc_info.value)


# ---------------------------------------------------------------------------
# Transient provider/network errors with tenacity exponential backoff
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "transient_failure",
    [
        httpx.Response(429, json={"error": {"message": "rate limit exceeded"}}),
        httpx.Response(500, json={"error": {"message": "internal server error"}}),
        httpx.Response(502, text="Bad Gateway"),
        httpx.Response(503, text="Service Unavailable"),
        httpx.Response(504, text="Gateway Timeout"),
        httpx.Response(408, json={"error": {"message": "request timeout"}}),
        httpx.ReadTimeout("request timed out after 20s"),
        httpx.ConnectError("connection reset by peer"),
        httpx.RemoteProtocolError("server disconnected unexpectedly"),
    ],
)
async def test_transient_errors_retry_with_exponential_backoff_and_recover(
    transient_failure: httpx.Response | Exception,
) -> None:
    delays: list[float] = []
    service = _build_service(
        transport_max_attempts=3,
        backoff_multiplier=1.0,
        backoff_min_seconds=1.0,
        backoff_max_seconds=8.0,
        sleep_delays=delays,
    )

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(TEST_ENDPOINT).mock(
            side_effect=[
                transient_failure,
                transient_failure,
                _chat_completion_response(_valid_payload_json()),
            ],
        )

        async with service:
            result = await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="Generate JSON",
            )

    assert route.call_count == 3
    assert len(delays) == 2
    assert delays[0] >= 1.0
    assert delays[1] > delays[0]
    assert result.grammar_score == 88


@pytest.mark.parametrize(
    ("transient_failure", "expected_status"),
    [
        (httpx.Response(429, json={"error": {"message": f"limit {TEST_API_KEY}"}}), 429),
        (httpx.Response(500, json={"error": {"message": f"boom {TEST_API_KEY}"}}), 500),
        (httpx.Response(503, text=f"unavailable {TEST_API_KEY}"), 503),
        (httpx.ReadTimeout(f"timeout using {TEST_API_KEY}"), None),
        (httpx.ConnectError(f"disconnect using {TEST_API_KEY}"), None),
    ],
)
async def test_transient_errors_raise_llm_unavailable_after_exhausting_retries(
    transient_failure: httpx.Response | Exception,
    expected_status: int | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    delays: list[float] = []
    service = _build_service(
        transport_max_attempts=3,
        backoff_multiplier=1.0,
        backoff_min_seconds=1.0,
        backoff_max_seconds=8.0,
        sleep_delays=delays,
    )

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(TEST_ENDPOINT).mock(
            side_effect=[transient_failure, transient_failure, transient_failure],
        )

        with caplog.at_level("WARNING"):
            async with service:
                with pytest.raises(LLMUnavailableError) as exc_info:
                    await service.generate_structured(
                        response_model=SampleStructuredOutput,
                        user_prompt="Generate JSON",
                    )

    # Exactly 3 transport attempts (never multiplied by outer parse retry loop)
    assert route.call_count == 3
    assert len(delays) == 2
    assert delays[1] > delays[0] > 0
    assert exc_info.value.status_code == expected_status
    assert exc_info.value.__cause__ is None
    assert TEST_API_KEY not in str(exc_info.value)
    assert TEST_API_KEY not in caplog.text


async def test_transient_recovery_plus_malformed_json_performs_single_parse_retry() -> None:
    delays: list[float] = []
    service = _build_service(transport_max_attempts=3, sleep_delays=delays)

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(TEST_ENDPOINT).mock(
            side_effect=[
                httpx.Response(429, json={"error": {"message": "too many requests"}}),
                _chat_completion_response("{malformed"),
                _chat_completion_response(_valid_payload_json()),
            ],
        )

        async with service:
            result = await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="Generate JSON",
            )

    assert route.call_count == 3
    assert len(delays) == 1
    assert result.grammar_score == 88


async def test_parse_retry_propagates_non_retriable_auth_error_without_masking() -> None:
    delays: list[float] = []
    service = _build_service(transport_max_attempts=3, sleep_delays=delays)

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(TEST_ENDPOINT).mock(
            side_effect=[
                _chat_completion_response("{malformed"),
                httpx.Response(401, json={"error": {"message": f"revoked {TEST_API_KEY}"}}),
            ],
        )

        async with service:
            with pytest.raises(LLMAuthenticationError) as exc_info:
                await service.generate_structured(
                    response_model=SampleStructuredOutput,
                    user_prompt="Generate JSON",
                )

    assert route.call_count == 2
    assert delays == []
    assert exc_info.value.status_code == 401
    assert TEST_API_KEY not in str(exc_info.value)


# ---------------------------------------------------------------------------
# Non-retriable errors: fast-fail without retries or API key leakage
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "expected_exc_type"),
    [
        (400, LLMRequestError),
        (401, LLMAuthenticationError),
        (403, LLMAuthenticationError),
        (404, LLMRequestError),
        (422, LLMRequestError),
    ],
)
async def test_non_retriable_http_errors_fail_immediately_without_retries_or_key_leak(
    status_code: int,
    expected_exc_type: type[LLMError],
    caplog: pytest.LogCaptureFixture,
) -> None:
    delays: list[float] = []
    service = _build_service(transport_max_attempts=3, sleep_delays=delays)

    # Deliberately echo the API key in the upstream error body to prove zero leakage
    leaking_body = {
        "error": {
            "message": f"Upstream rejected key {TEST_API_KEY} for request",
            "type": "invalid_request_error",
        },
    }

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(TEST_ENDPOINT).mock(
            return_value=httpx.Response(status_code, json=leaking_body),
        )

        with caplog.at_level("WARNING"):
            async with service:
                with pytest.raises(expected_exc_type) as exc_info:
                    await service.generate_structured(
                        response_model=SampleStructuredOutput,
                        user_prompt="Generate JSON",
                    )

    assert route.call_count == 1
    assert delays == []
    assert getattr(exc_info.value, "status_code", None) == status_code
    assert exc_info.value.__cause__ is None
    assert TEST_API_KEY not in str(exc_info.value)
    assert TEST_API_KEY not in repr(exc_info.value)
    assert TEST_API_KEY not in caplog.text


@pytest.mark.parametrize("missing_key", [None, "", "   ", "\t\n"])
async def test_missing_or_empty_llm_api_key_fails_immediately_with_zero_http_calls(
    missing_key: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Even if OPENAI_API_KEY exists in the environment, LLMService must NOT fall back to it
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-fallback-must-be-ignored")

    delays: list[float] = []
    service = _build_service(api_key=missing_key, sleep_delays=delays)

    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(TEST_ENDPOINT).mock(
            return_value=_chat_completion_response(_valid_payload_json()),
        )

        async with service:
            with pytest.raises(LLMConfigurationError) as exc_info:
                await service.generate_structured(
                    response_model=SampleStructuredOutput,
                    user_prompt="Generate JSON",
                )

    assert route.call_count == 0
    assert delays == []
    assert "sk-env-fallback-must-be-ignored" not in str(exc_info.value)


@pytest.mark.parametrize(
    "override_kwargs",
    [
        {"base_url": ""},
        {"base_url": "   "},
        {"model": ""},
        {"model": "   "},
    ],
)
async def test_missing_base_url_or_model_override_raises_configuration_error(
    override_kwargs: dict[str, str],
) -> None:
    settings = Settings(
        _env_file=None,
        llm_base_url=TEST_BASE_URL,
        llm_api_key=TEST_API_KEY,
        llm_model=TEST_MODEL,
    )
    service = LLMService(settings=settings, **override_kwargs)

    async with service:
        with pytest.raises(LLMConfigurationError):
            await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="Generate JSON",
            )


# ---------------------------------------------------------------------------
# Argument validation edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"timeout": 0},
        {"timeout": -5.0},
        {"timeout": float("inf")},
        {"timeout": float("nan")},
        {"timeout": True},
        {"max_parse_retries": -1},
        {"max_parse_retries": True},
        {"transport_max_attempts": 0},
        {"transport_max_attempts": False},
        {"backoff_multiplier": -1.0},
        {"backoff_min_seconds": -0.5},
        {"backoff_min_seconds": 5.0, "backoff_max_seconds": 2.0},
    ],
)
def test_llm_service_rejects_invalid_numeric_configuration(bad_kwargs: dict[str, Any]) -> None:
    settings = Settings(
        _env_file=None,
        llm_base_url=TEST_BASE_URL,
        llm_api_key=TEST_API_KEY,
        llm_model=TEST_MODEL,
    )
    with pytest.raises(ValueError):
        LLMService(settings=settings, **bad_kwargs)


async def test_generate_structured_validates_response_model_and_prompt_arguments() -> None:
    service = _build_service()

    async with service:
        with pytest.raises(TypeError):
            await service.generate_structured(
                response_model=dict,  # type: ignore[arg-type]
                user_prompt="Hi",
            )

        with pytest.raises(ValueError):
            await service.generate_structured(
                response_model=SampleStructuredOutput,
            )

        with pytest.raises(ValueError):
            await service.generate_structured(
                response_model=SampleStructuredOutput,
                messages=[{"role": "user", "content": "Hi"}],
                user_prompt="Also prompt",
            )

        with pytest.raises(ValueError):
            await service.generate_structured(
                response_model=SampleStructuredOutput,
                messages=[],
            )

        with pytest.raises(ValueError):
            await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="   ",
            )

        with pytest.raises(ValueError):
            await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="Hi",
                max_tokens=0,
            )


# ---------------------------------------------------------------------------
# Usage extraction, telemetry recording, structured logs, and fail-safety
# ---------------------------------------------------------------------------


def test_usage_record_is_immutable_and_allowed_call_types_match_spec() -> None:
    expected_call_types = frozenset(
        {
            "exercise_generate",
            "exercise_generate_batch",
            "answer_evaluate",
            "vocab_enrich",
            "other",
        },
    )
    assert expected_call_types == ALLOWED_LLM_CALL_TYPES
    assert DEFAULT_LLM_CALL_TYPE == "other"

    record = LLMUsageRecord(
        user_id=5_123_456_789,
        call_type="exercise_generate",
        model="mock-chat-model",
        prompt_tokens=100,
        prompt_cache_hit_tokens=64,
        completion_tokens=40,
        total_tokens=140,
        duration_ms=250,
        parse_succeeded=True,
    )
    with pytest.raises(AttributeError):
        record.prompt_tokens = 999  # type: ignore[misc]


def test_extract_usage_tokens_handles_direct_nested_dict_model_extra_and_invalid_values() -> None:
    # 1. Dict with direct prompt_cache_hit_tokens and computed total_tokens
    dict_completion = SimpleNamespace(
        usage={
            "prompt_tokens": 120,
            "completion_tokens": 35,
            "prompt_cache_hit_tokens": 80,
        },
    )
    assert _extract_usage_tokens(dict_completion) == (120, 80, 35, 155)

    # 2. Object with Pydantic-style model_extra for direct prompt_cache_hit_tokens
    extra_completion = SimpleNamespace(
        usage=SimpleNamespace(
            prompt_tokens=200,
            completion_tokens=50,
            total_tokens=None,
            model_extra={"prompt_cache_hit_tokens": 128},
        ),
    )
    assert _extract_usage_tokens(extra_completion) == (200, 128, 50, 250)

    # 3. Standard nested prompt_tokens_details.cached_tokens (both object and dict)
    nested_obj_completion = SimpleNamespace(
        usage=SimpleNamespace(
            prompt_tokens=300,
            completion_tokens=60,
            total_tokens=360,
            prompt_tokens_details=SimpleNamespace(cached_tokens=192),
        ),
    )
    assert _extract_usage_tokens(nested_obj_completion) == (300, 192, 60, 360)

    nested_dict_completion = SimpleNamespace(
        usage={
            "prompt_tokens": 300,
            "completion_tokens": 60,
            "total_tokens": 360,
            "prompt_tokens_details": {"cached_tokens": 0},
        },
    )
    assert _extract_usage_tokens(nested_dict_completion) == (300, 0, 60, 360)

    # 4. Direct zero cache hits does NOT get overwritten by nested value
    zero_direct_completion = SimpleNamespace(
        usage={
            "prompt_tokens": 50,
            "completion_tokens": 10,
            "total_tokens": 60,
            "prompt_cache_hit_tokens": 0,
            "prompt_tokens_details": {"cached_tokens": 40},
        },
    )
    assert _extract_usage_tokens(zero_direct_completion) == (50, 0, 10, 60)

    # 5. Invalid types (bool, negative, float, string) coerced cleanly to None without raising
    invalid_completion = SimpleNamespace(
        usage={
            "prompt_tokens": True,
            "completion_tokens": -5,
            "total_tokens": 12.5,
            "prompt_cache_hit_tokens": "64",
            "prompt_tokens_details": {"cached_tokens": False},
        },
    )
    assert _extract_usage_tokens(invalid_completion) == (None, None, None, None)

    # 6. Explicitly invalid total_tokens (e.g. negative/bool) becomes None (not recomputed)
    invalid_total_completion = SimpleNamespace(
        usage={
            "prompt_tokens": 100,
            "completion_tokens": 25,
            "total_tokens": -1,
        },
    )
    assert _extract_usage_tokens(invalid_total_completion) == (100, None, 25, None)

    # 7. Missing usage -> all None
    assert _extract_usage_tokens(SimpleNamespace(usage=None)) == (None, None, None, None)


@pytest.mark.parametrize(
    ("usage_payload", "expected_tokens"),
    [
        (
            {
                "prompt_tokens": 240,
                "completion_tokens": 60,
                "total_tokens": 300,
                "prompt_cache_hit_tokens": 128,
            },
            (240, 128, 60, 300),
        ),
        (
            {
                "prompt_tokens": 240,
                "completion_tokens": 60,
                "total_tokens": 300,
                "prompt_tokens_details": {"cached_tokens": 96},
            },
            (240, 96, 60, 300),
        ),
        (
            {
                "prompt_tokens": 150,
                "completion_tokens": 45,
            },
            (150, None, 45, 195),
        ),
        (
            {
                "prompt_tokens": 150,
                "completion_tokens": 45,
                "total_tokens": None,
            },
            (150, None, 45, 195),
        ),
        (
            {
                "prompt_tokens": True,
                "completion_tokens": -10,
                "total_tokens": 42.5,
                "prompt_cache_hit_tokens": "invalid",
            },
            (None, None, None, None),
        ),
        (
            None,
            (None, None, None, None),
        ),
    ],
)
async def test_generate_structured_records_usage_variants_from_http_response(
    usage_payload: dict[str, Any] | None,
    expected_tokens: tuple[int | None, int | None, int | None, int | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[LLMUsageRecord] = []

    async def capture(record: LLMUsageRecord) -> None:
        recorded.append(record)

    now_tick = 100.0
    monkeypatch.setattr("app.core.llm_service.time.perf_counter", lambda: now_tick)

    def _respond(_request: httpx.Request) -> httpx.Response:
        nonlocal now_tick
        now_tick += 0.345
        return _chat_completion_response(
            _valid_payload_json(),
            model="provider-resolved-model",
            usage=usage_payload,
        )

    service = _build_service(usage_recorder=capture)

    with respx.mock(assert_all_called=True) as mock:
        mock.post(TEST_ENDPOINT).mock(side_effect=_respond)
        async with service:
            result = await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="Generate JSON",
                call_type="exercise_generate",
                user_id=5_123_456_789,
            )

    assert result.grammar_score == 88
    assert len(recorded) == 1
    rec = recorded[0]
    assert rec.user_id == 5_123_456_789
    assert rec.call_type == "exercise_generate"
    assert rec.model == "provider-resolved-model"
    assert (
        rec.prompt_tokens,
        rec.prompt_cache_hit_tokens,
        rec.completion_tokens,
        rec.total_tokens,
    ) == expected_tokens
    assert rec.duration_ms == 345
    assert rec.parse_succeeded is True


async def test_generate_structured_usage_model_fallback_truncation_and_call_type_fallback() -> None:
    recorded: list[LLMUsageRecord] = []

    async def capture(record: LLMUsageRecord) -> None:
        recorded.append(record)

    long_model = "m" * 200
    service = _build_service(model=TEST_MODEL, usage_recorder=capture)

    with respx.mock(assert_all_called=True) as mock:
        mock.post(TEST_ENDPOINT).mock(
            side_effect=[
                # Blank completion.model -> falls back to self._model
                _chat_completion_response(_valid_payload_json(), model="   "),
                # Overlong completion.model -> truncated to 128 chars
                _chat_completion_response(_valid_payload_json(), model=long_model),
            ],
        )
        async with service:
            await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="Call 1",
                call_type=None,
                user_id=None,
            )
            await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="Call 2",
                call_type="unrecognized_type",  # type: ignore[arg-type]
                user_id=True,  # type: ignore[arg-type]
            )

    assert len(recorded) == 2
    assert recorded[0].model == TEST_MODEL
    assert recorded[0].call_type == "other"
    assert recorded[0].user_id is None
    assert recorded[0].duration_ms is not None and recorded[0].duration_ms >= 0

    assert recorded[1].model == "m" * MAX_USAGE_MODEL_NAME_LENGTH
    assert len(recorded[1].model) == 128
    assert recorded[1].call_type == "other"
    assert recorded[1].user_id is None


async def test_parse_retry_records_two_attempts_with_separate_status_and_durations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[LLMUsageRecord] = []

    async def capture(record: LLMUsageRecord) -> None:
        recorded.append(record)

    now_tick = 10.0
    monkeypatch.setattr("app.core.llm_service.time.perf_counter", lambda: now_tick)
    responses = [
        (
            0.120,
            _chat_completion_response(
                "{not-json",
                usage={"prompt_tokens": 100, "completion_tokens": 15, "total_tokens": 115},
            ),
        ),
        (
            0.450,
            _chat_completion_response(
                _valid_payload_json(),
                usage={
                    "prompt_tokens": 100,
                    "prompt_cache_hit_tokens": 80,
                    "completion_tokens": 45,
                    "total_tokens": 145,
                },
            ),
        ),
    ]

    def _respond(_request: httpx.Request) -> httpx.Response:
        nonlocal now_tick
        delta, response = responses.pop(0)
        now_tick += delta
        return response

    service = _build_service(usage_recorder=capture)

    with respx.mock(assert_all_called=True) as mock:
        mock.post(TEST_ENDPOINT).mock(side_effect=_respond)
        async with service:
            result = await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="Generate JSON",
                call_type="answer_evaluate",
                user_id=777,
            )

    assert result.grammar_score == 88
    assert len(recorded) == 2

    first, second = recorded
    assert first.parse_succeeded is False
    assert first.prompt_tokens == 100
    assert first.completion_tokens == 15
    assert first.total_tokens == 115
    assert first.duration_ms == 120
    assert first.call_type == "answer_evaluate"
    assert first.user_id == 777

    assert second.parse_succeeded is True
    assert second.prompt_tokens == 100
    assert second.prompt_cache_hit_tokens == 80
    assert second.completion_tokens == 45
    assert second.total_tokens == 145
    assert second.duration_ms == 450
    assert second.call_type == "answer_evaluate"
    assert second.user_id == 777


async def test_double_parse_failure_records_two_false_records_before_raising() -> None:
    recorded: list[LLMUsageRecord] = []

    async def capture(record: LLMUsageRecord) -> None:
        recorded.append(record)

    service = _build_service(usage_recorder=capture)

    with respx.mock(assert_all_called=True) as mock:
        mock.post(TEST_ENDPOINT).mock(
            side_effect=[
                _chat_completion_response(
                    "",
                    usage={"prompt_tokens": 50, "completion_tokens": 0, "total_tokens": 50},
                ),
                _chat_completion_response(
                    "{bad}",
                    usage={"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55},
                ),
            ],
        )
        async with service:
            with pytest.raises(LLMInvalidResponseError):
                await service.generate_structured(
                    response_model=SampleStructuredOutput,
                    user_prompt="Generate JSON",
                    call_type="vocab_enrich",
                    user_id=42,
                )

    assert len(recorded) == 2
    assert [r.parse_succeeded for r in recorded] == [False, False]
    assert [r.total_tokens for r in recorded] == [50, 55]
    assert all(r.call_type == "vocab_enrich" and r.user_id == 42 for r in recorded)


@pytest.mark.parametrize(
    ("failure", "expected_exc"),
    [
        (httpx.ReadTimeout("timeout"), LLMUnavailableError),
        (httpx.ConnectError("connection dropped"), LLMUnavailableError),
        (httpx.Response(401, json={"error": {"message": "unauthorized"}}), LLMAuthenticationError),
        (httpx.Response(403, json={"error": {"message": "forbidden"}}), LLMAuthenticationError),
        (httpx.Response(429, json={"error": {"message": "rate limited"}}), LLMUnavailableError),
        (httpx.Response(503, text="service unavailable"), LLMUnavailableError),
    ],
)
async def test_transport_and_http_errors_emit_zero_usage_records(
    failure: httpx.Response | Exception,
    expected_exc: type[LLMError],
) -> None:
    recorded: list[LLMUsageRecord] = []

    async def capture(record: LLMUsageRecord) -> None:
        recorded.append(record)

    service = _build_service(transport_max_attempts=2, usage_recorder=capture)

    with respx.mock(assert_all_called=True) as mock:
        mock.post(TEST_ENDPOINT).mock(side_effect=[failure, failure])
        async with service:
            with pytest.raises(expected_exc):
                await service.generate_structured(
                    response_model=SampleStructuredOutput,
                    user_prompt="Generate JSON",
                    call_type="exercise_generate",
                    user_id=101,
                )

    assert recorded == []


async def test_configuration_error_emits_zero_usage_records() -> None:
    recorded: list[LLMUsageRecord] = []

    async def capture(record: LLMUsageRecord) -> None:
        recorded.append(record)

    service = _build_service(api_key=None, usage_recorder=capture)

    async with service:
        with pytest.raises(LLMConfigurationError):
            await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="Generate JSON",
                call_type="exercise_generate",
                user_id=101,
            )

    assert recorded == []


async def test_transient_retry_then_success_emits_single_usage_record() -> None:
    recorded: list[LLMUsageRecord] = []

    async def capture(record: LLMUsageRecord) -> None:
        recorded.append(record)

    service = _build_service(transport_max_attempts=3, usage_recorder=capture)

    with respx.mock(assert_all_called=True) as mock:
        mock.post(TEST_ENDPOINT).mock(
            side_effect=[
                httpx.Response(429, json={"error": {"message": "slow down"}}),
                _chat_completion_response(
                    _valid_payload_json(),
                    usage={"prompt_tokens": 90, "completion_tokens": 30, "total_tokens": 120},
                ),
            ],
        )
        async with service:
            result = await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="Generate JSON",
                call_type="exercise_generate_batch",
                user_id=555,
            )

    assert result.grammar_score == 88
    assert len(recorded) == 1
    assert recorded[0].call_type == "exercise_generate_batch"
    assert recorded[0].total_tokens == 120
    assert recorded[0].parse_succeeded is True


async def test_failing_usage_recorder_logs_warning_and_never_breaks_call_or_parse_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    recorder_calls: list[bool] = []

    async def exploding_recorder(record: LLMUsageRecord) -> None:
        recorder_calls.append(record.parse_succeeded)
        raise RuntimeError("simulated DB outage")

    service = _build_service(usage_recorder=exploding_recorder)

    with respx.mock(assert_all_called=True) as mock:
        mock.post(TEST_ENDPOINT).mock(
            side_effect=[
                _chat_completion_response("{broken"),
                _chat_completion_response(
                    _valid_payload_json(),
                    usage={"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100},
                ),
            ],
        )
        with caplog.at_level("WARNING", logger="app.core.llm_service"):
            async with service:
                result = await service.generate_structured(
                    response_model=SampleStructuredOutput,
                    user_prompt="Generate JSON",
                    call_type="exercise_generate",
                    user_id=321,
                )

    assert result.grammar_score == 88
    assert recorder_calls == [False, True]
    assert "LLM usage recorder failed" in caplog.text
    assert "RuntimeError" in caplog.text
    assert TEST_API_KEY not in caplog.text


async def test_structured_info_log_contains_usage_metadata_without_secrets_or_prompts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_system = "SYSTEM_SECRET_PROMPT_XYZ_999"
    secret_user = "USER_SECRET_ANSWER_TMA_INIT_DATA_hash=abcdef123456"
    service = _build_service()

    with respx.mock(assert_all_called=True) as mock:
        mock.post(TEST_ENDPOINT).mock(
            return_value=_chat_completion_response(
                _valid_payload_json(),
                usage={
                    "prompt_tokens": 210,
                    "prompt_cache_hit_tokens": 120,
                    "completion_tokens": 55,
                    "total_tokens": 265,
                },
            ),
        )
        with caplog.at_level("INFO", logger="app.core.llm_service"):
            async with service:
                await service.generate_structured(
                    response_model=SampleStructuredOutput,
                    system_prompt=secret_system,
                    user_prompt=secret_user,
                    call_type="answer_evaluate",
                    user_id=9_001_002_003,
                )

    usage_logs = [
        entry for entry in caplog.records if getattr(entry, "llm_usage", None) is not None
    ]
    assert len(usage_logs) == 1
    log_entry = usage_logs[0]
    assert log_entry.levelname == "INFO"
    assert log_entry.llm_usage["user_id"] == 9_001_002_003  # type: ignore[attr-defined]
    assert log_entry.llm_usage["call_type"] == "answer_evaluate"  # type: ignore[attr-defined]
    assert log_entry.llm_usage["model"] == TEST_MODEL  # type: ignore[attr-defined]
    assert log_entry.llm_usage["prompt_tokens"] == 210  # type: ignore[attr-defined]
    assert log_entry.llm_usage["prompt_cache_hit_tokens"] == 120  # type: ignore[attr-defined]
    assert log_entry.llm_usage["completion_tokens"] == 55  # type: ignore[attr-defined]
    assert log_entry.llm_usage["total_tokens"] == 265  # type: ignore[attr-defined]
    assert log_entry.llm_usage["parse_succeeded"] is True  # type: ignore[attr-defined]

    full_log_text = caplog.text
    assert "call_type=answer_evaluate" in full_log_text
    assert "user_id=9001002003" in full_log_text
    assert "total_tokens=265" in full_log_text
    assert TEST_API_KEY not in full_log_text
    assert secret_system not in full_log_text
    assert secret_user not in full_log_text
    assert "Гарна відповідь" not in full_log_text
    assert "die Verspätung" not in full_log_text


async def test_record_llm_usage_absorbs_unconfigured_database_url_safely(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    get_settings.cache_clear()
    await dispose_engine()

    record = LLMUsageRecord(
        user_id=12345,
        call_type="other",
        model=TEST_MODEL,
        prompt_tokens=10,
        prompt_cache_hit_tokens=0,
        completion_tokens=5,
        total_tokens=15,
        duration_ms=42,
        parse_succeeded=True,
    )
    try:
        with caplog.at_level("WARNING", logger="app.db.llm_usage"):
            await record_llm_usage(record)
        assert "session factory unavailable" in caplog.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.parametrize("valid_call_type", sorted(ALLOWED_LLM_CALL_TYPES))
async def test_generate_structured_preserves_every_allowed_call_type(
    valid_call_type: LLMCallType,
) -> None:
    recorded: list[LLMUsageRecord] = []

    async def capture(record: LLMUsageRecord) -> None:
        recorded.append(record)

    service = _build_service(usage_recorder=capture)
    with respx.mock(assert_all_called=True) as mock:
        mock.post(TEST_ENDPOINT).mock(
            return_value=_chat_completion_response(_valid_payload_json()),
        )
        async with service:
            await service.generate_structured(
                response_model=SampleStructuredOutput,
                user_prompt="Hi",
                call_type=valid_call_type,
                user_id=123,
            )

    assert len(recorded) == 1
    assert recorded[0].call_type == valid_call_type
