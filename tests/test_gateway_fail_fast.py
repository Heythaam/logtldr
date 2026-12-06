"""Fail fast on call errors, retry only on bad output (LT-53).

Proves:
  - An invalid API key fails after exactly 1 call, cloud or local
  - Rate limits, connection errors, timeouts, missing models and oversized
    input also fail after 1 call, each with an actionable message
  - The json_schema fallback only fires when json_schema itself is rejected,
    and is remembered for later calls
  - Bad JSON is still retried, and a call error during a retry stops at once
  - Bugs in our own code are not disguised as provider errors
"""

from typing import Any
from unittest.mock import MagicMock, patch

import litellm
import pytest

from logtldr.config import Config
from logtldr.llm_gateway import MAX_ATTEMPTS, LLMCallError, LLMGateway
from logtldr.models import CompressedView, LLMResponse

VIEW = CompressedView(
    templates=[], anomalies=[], timeline_candidates=[], sample_lines=[],
    statistics={}, metadata={}, estimated_tokens=0,
)
GOOD_JSON = '{"status": "ok", "verdict": "All clear"}'


def _reply(text: str) -> MagicMock:
    reply = MagicMock()
    reply.choices = [MagicMock()]
    reply.choices[0].message.content = text
    return reply


def _cloud() -> LLMGateway:
    return LLMGateway(Config(model="groq/llama-3.3-70b-versatile", api_base=None,
                             local=False, api_key="bad-key"))


def _local() -> LLMGateway:
    # api_key set so the Ollama reachability check is skipped
    return LLMGateway(Config(model="ollama/qwen2.5:7b", api_base="http://localhost:11434",
                             local=True, api_key="x"))


def _errors() -> dict[str, Any]:
    """Real LiteLLM exception instances, as the provider layer raises them."""
    return {
        "auth": litellm.AuthenticationError("Invalid API Key", "groq", "groq/x"),
        "denied": litellm.PermissionDeniedError("forbidden", "groq", "groq/x", MagicMock()),
        "rate": litellm.RateLimitError("Rate limit reached", "groq", "groq/x"),
        "conn": litellm.APIConnectionError("Connection refused", "ollama", "ollama/x"),
        "timeout": litellm.Timeout("Request timed out", "groq/x", "groq"),
        "notfound": litellm.NotFoundError("model not found", "ollama", "ollama/x"),
        "ctx": litellm.ContextWindowExceededError("too many tokens", "groq/x", "groq"),
        "server": litellm.InternalServerError("boom", "groq", "groq/x"),
    }


# ── The acceptance criterion ─────────────────────────────────────────


@patch("litellm.completion")
def test_invalid_key_fails_after_one_call_cloud(mock_completion: MagicMock) -> None:
    """Before LT-53 this made 6 calls (3 attempts x json_schema + fallback)."""
    mock_completion.side_effect = _errors()["auth"]

    with pytest.raises(LLMCallError, match="rejected the API key") as exc:
        _cloud().call_summarize(VIEW, LLMResponse)

    assert mock_completion.call_count == 1
    assert "logtldr config set-key groq" in str(exc.value)
    assert isinstance(exc.value.__cause__, litellm.AuthenticationError)


@patch("litellm.completion")
def test_invalid_key_fails_after_one_call_local(mock_completion: MagicMock) -> None:
    mock_completion.side_effect = _errors()["auth"]

    with pytest.raises(LLMCallError):
        _local().call_summarize(VIEW, LLMResponse)

    assert mock_completion.call_count == 1


# ── Every other call error also stops at once, with a useful message ─


@pytest.mark.parametrize("kind, gateway, expected", [
    ("denied", _cloud, "rejected the API key"),
    ("rate", _cloud, "rate limit or quota reached"),
    ("conn", _local, "Start it with: ollama serve"),
    ("conn", _cloud, "Check your network connection"),
    ("timeout", _cloud, "could not reach groq"),
    ("notfound", _local, "ollama pull qwen2.5:7b"),
    ("ctx", _cloud, "too large for groq/llama-3.3-70b-versatile"),
    ("server", _cloud, "having problems right now"),
])
@patch("litellm.completion")
def test_call_errors_fail_after_one_call(
    mock_completion: MagicMock, kind: str, gateway: Any, expected: str
) -> None:
    mock_completion.side_effect = _errors()[kind]

    with pytest.raises(LLMCallError, match=expected):
        gateway().call_summarize(VIEW, LLMResponse)

    assert mock_completion.call_count == 1


# ── json_schema fallback ─────────────────────────────────────────────


@patch("litellm.completion")
def test_json_schema_rejected_falls_back_and_is_remembered(mock_completion: MagicMock) -> None:
    """A provider without json_schema support costs one extra call, once."""
    unsupported = litellm.BadRequestError("response_format json_schema not supported", "groq/x", "groq")
    mock_completion.side_effect = [unsupported, _reply(GOOD_JSON), _reply(GOOD_JSON)]
    gateway = _cloud()

    assert gateway.call_summarize(VIEW, LLMResponse).status == "ok"
    assert mock_completion.call_count == 2           # json_schema, then plain

    assert gateway.call_summarize(VIEW, LLMResponse).status == "ok"
    assert mock_completion.call_count == 3           # plain only, no json_schema retry
    assert "response_format" not in mock_completion.call_args.kwargs


@patch("litellm.completion")
def test_context_window_error_does_not_trigger_fallback(mock_completion: MagicMock) -> None:
    """Too-large input is a BadRequestError too, but plain mode wouldn't fix it."""
    mock_completion.side_effect = _errors()["ctx"]

    with pytest.raises(LLMCallError):
        _cloud().call_summarize(VIEW, LLMResponse)

    assert mock_completion.call_count == 1


# ── Bad output is still retried ──────────────────────────────────────


@patch("litellm.completion")
def test_bad_json_still_retried_up_to_max(mock_completion: MagicMock) -> None:
    mock_completion.return_value = _reply("this is not json")

    with pytest.raises(RuntimeError, match=f"invalid JSON after {MAX_ATTEMPTS} attempts"):
        _local().call_summarize(VIEW, LLMResponse)

    assert mock_completion.call_count == MAX_ATTEMPTS


@patch("litellm.completion")
def test_empty_reply_is_retried(mock_completion: MagicMock) -> None:
    mock_completion.side_effect = [_reply(""), _reply(GOOD_JSON)]

    assert _local().call_summarize(VIEW, LLMResponse).status == "ok"
    assert mock_completion.call_count == 2


@patch("litellm.completion")
def test_call_error_during_retry_stops_immediately(mock_completion: MagicMock) -> None:
    """Bad JSON, then the key gets rejected: stop there, don't burn the last attempt."""
    mock_completion.side_effect = [_reply("not json"), _errors()["rate"]]

    with pytest.raises(LLMCallError, match="rate limit"):
        _local().call_summarize(VIEW, LLMResponse)

    assert mock_completion.call_count == 2


# ── Our own bugs stay visible ────────────────────────────────────────


@patch("litellm.completion", side_effect=TypeError("unexpected keyword 'tempreature'"))
def test_non_provider_errors_are_not_rewritten(mock_completion: MagicMock) -> None:
    """A TypeError in our call is a bug: re-raise it as-is, not as a provider error."""
    with pytest.raises(TypeError, match="tempreature"):
        _local().call_summarize(VIEW, LLMResponse)

    assert mock_completion.call_count == 1