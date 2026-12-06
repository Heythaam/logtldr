"""LiteLLM integration (AD-4)."""

import importlib.util
import os
import sys
from typing import Any, Optional, TypeVar
from urllib.parse import urlparse

import httpx
import litellm
from pydantic import BaseModel, ValidationError

from logtldr.config import Config
from logtldr.models import CompressedView
from logtldr.prompt import build_messages

T = TypeVar("T", bound=BaseModel)

TRACING_ENV = "LOGTLDR_TRACING"
_LANGFUSE = "langfuse"


def tracing_requested() -> bool:
    """True if the user explicitly opted into Langfuse tracing."""
    return os.environ.get(TRACING_ENV, "").strip().lower() in {"1", "true", "yes"}


def _langfuse_installed() -> bool:
    return importlib.util.find_spec(_LANGFUSE) is not None


MAX_ATTEMPTS = 3


class LLMCallError(RuntimeError):
    """The LLM call itself failed (auth, network, limits). Retrying won't help."""


def _is_provider_error(exc: Exception) -> bool:
    """True for errors raised by LiteLLM / the provider SDK / HTTP, not bugs in our code."""
    module = type(exc).__module__
    return module.startswith(("litellm", "openai", "httpx", "httpcore"))


def _explain(exc: Exception, model: str) -> str:
    """A short, actionable message for a failed LLM call."""
    provider, _, name = model.partition("/")
    if isinstance(exc, (litellm.AuthenticationError, litellm.PermissionDeniedError)):
        return f"{provider} rejected the API key. Set a valid one with: logtldr config set-key {provider}"
    if isinstance(exc, litellm.ContextWindowExceededError):
        return f"the log is too large for {model}. Try a shorter log or a model with a bigger context."
    if isinstance(exc, litellm.RateLimitError):
        return f"{provider} rate limit or quota reached. Wait a moment and retry, or use a shorter log."
    if isinstance(exc, litellm.NotFoundError):
        hint = f" Pull it first: ollama pull {name}" if provider == "ollama" else ""
        return f"model {model} was not found.{hint}"
    if isinstance(exc, (litellm.APIConnectionError, litellm.Timeout)):
        hint = " Is Ollama running? Start it with: ollama serve" if provider == "ollama" \
            else " Check your network connection."
        return f"could not reach {provider}.{hint}"
    if isinstance(exc, (litellm.InternalServerError, litellm.ServiceUnavailableError)):
        return f"{provider} is having problems right now. Try again later."
    return f"{provider} returned an error: {exc}"


def _json_schema_unsupported(exc: Exception) -> bool:
    """True if the provider rejected the json_schema response format itself."""
    if isinstance(exc, (litellm.ContextWindowExceededError, litellm.ContentPolicyViolationError)):
        return False
    return isinstance(exc, (litellm.BadRequestError, litellm.UnprocessableEntityError))


class LLMGateway:
    """Handles all LLM calls, enforcing localhost restrictions."""

    def __init__(self, config: Config):
        self.config = config
        self.model = config.model
        self.api_base = config.api_base
        self.local = config.local

        # 1. If --local, validate api_base is localhost
        if self.local:
            if not self.api_base:
                raise ValueError("--local mode requires an api_base (e.g. http://localhost:11434).")
            self._validate_localhost_endpoint(self.api_base)

            # 2. If no API key and Ollama is not reachable, raise a clear error
            if not config.api_key:
                self._check_ollama_reachable(self.api_base)

        # Set LiteLLM globals (as per AD-4). Always assign: None resets any endpoint
        # left over from an earlier call, so LiteLLM routes by model prefix (xai/..., openai/...).
        litellm.api_base = self.api_base
        if config.api_key:
            litellm.api_key = config.api_key

        self.tracing = self._configure_tracing()
        # Flipped to False the first time a provider rejects json_schema
        self._json_schema_ok = True

    def _configure_tracing(self) -> bool:
        """Turn Langfuse tracing on only if the user opted in (LT-47).

        Tracing sends redacted prompts and responses to Langfuse, so it needs
        an explicit LOGTLDR_TRACING=1, never runs in local mode, and needs the
        optional extra (pip install "logtldr[tracing]"). Langfuse is always
        removed from LiteLLM's callbacks first, because they are process-wide
        and could be left over from earlier code; other callbacks are kept.
        """
        enable = False
        if tracing_requested():
            if self.local:
                print(
                    f"logtldr: {TRACING_ENV} ignored in local mode; "
                    "no data leaves your machine.",
                    file=sys.stderr,
                )
            elif not _langfuse_installed():
                print(
                    f"logtldr: {TRACING_ENV}=1 but langfuse is not installed; "
                    'run: pip install "logtldr[tracing]". Tracing disabled.',
                    file=sys.stderr,
                )
            else:
                enable = True
                print(
                    "logtldr: tracing on; redacted prompts and responses "
                    "are sent to Langfuse.",
                    file=sys.stderr,
                )

        for attr in ("success_callback", "failure_callback"):
            callbacks = [cb for cb in (getattr(litellm, attr) or []) if cb != _LANGFUSE]
            if enable:
                callbacks.append(_LANGFUSE)
            setattr(litellm, attr, callbacks)
        return enable

    def _validate_localhost_endpoint(self, api_base: str) -> None:
        """Check that api_base is localhost. Fails closed."""
        parsed = urlparse(api_base)
        hostname = parsed.hostname or ""
        allowlist = {"localhost", "127.0.0.1", "::1"}
        
        if hostname not in allowlist:
            raise ValueError(
                f"--local mode requires localhost endpoint; got {hostname}. "
                f"Check your config (api_base={api_base}) or omit --local for external API."
            )

    def _check_ollama_reachable(self, api_base: str) -> None:
        """Ensure Ollama is actually running before we try to use it."""
        try:
            # Quick 1-second timeout to check if the server is up
            httpx.get(f"{api_base}/api/tags", timeout=1.0)
        except httpx.RequestError:
            raise ValueError(
                f"Ollama not running on {api_base}. "
                f"Check your config (api_base={api_base}) or provide an API key."
            )



    def call_summarize(self, compressed_view: CompressedView, schema: type[T]) -> T:
        """Ask the LLM for a summary, retrying only when its answer is unusable.

        Invalid JSON, a schema mismatch or an empty reply are retried (up to
        MAX_ATTEMPTS) with the bad reply fed back so the model can correct it.
        Any failure of the call itself (bad key, rate limit, network, missing
        model) raises LLMCallError immediately: retrying would only repeat it.
        """
        messages = build_messages(compressed_view)
        problem = "no attempts made"

        for _attempt in range(MAX_ATTEMPTS):
            try:
                raw_text = self._complete(messages, schema)
            except Exception as exc:
                if _is_provider_error(exc):
                    raise LLMCallError(_explain(exc, self.model)) from exc
                raise

            if not raw_text:
                problem = "empty response"
            else:
                try:
                    return schema.model_validate_json(raw_text)
                except ValidationError as exc:
                    problem = str(exc)

            # Feed the bad reply back so the LLM can self-correct
            messages = messages + [
                {"role": "assistant", "content": raw_text or ""},
                {"role": "user", "content": "That was not valid JSON. Return only valid JSON matching the schema."},
            ]

        raise RuntimeError(f"LLM returned invalid JSON after {MAX_ATTEMPTS} attempts: {problem}")

    def _complete(self, messages: list[dict[str, str]], schema: type[T]) -> Optional[str]:
        """One LLM request. Returns the raw reply text."""
        if self.model.startswith("ollama/"):
            # Ollama: json_schema always fails, go straight to plain completion
            response = litellm.completion(
                model=self.model,
                messages=messages,
                temperature=self.config.temperature,
                **self._get_ollama_params(),
            )
            return response.choices[0].message.content  # type: ignore[no-any-return]

        if self._json_schema_ok:
            try:
                response = litellm.completion(
                    model=self.model,
                    messages=messages,
                    temperature=self.config.temperature,
                    response_format={
                        "type": "json_schema",
                        "json_schema": {"name": "summary", "schema": schema.model_json_schema()},
                    },
                )
                return response.choices[0].message.content  # type: ignore[no-any-return]
            except Exception as exc:
                if not _json_schema_unsupported(exc):
                    raise
                # Provider doesn't support json_schema: remember, use plain mode
                self._json_schema_ok = False

        response = litellm.completion(
            model=self.model,
            messages=messages,
            temperature=self.config.temperature,
        )
        return response.choices[0].message.content  # type: ignore[no-any-return]

    def _get_ollama_params(self) -> dict[str, Any]:
        """Ollama-specific parameters."""
        if "ollama" in self.model:
            return {"num_ctx": self.config.num_ctx}
        return {}