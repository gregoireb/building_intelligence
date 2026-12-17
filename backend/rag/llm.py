"""Provider-agnostic chat model factory.

The agent only depends on LangChain's `BaseChatModel` interface (`invoke`, `bind_tools`),
so switching provider is a configuration change (`LLM_PROVIDER`, `LLM_MODEL`, API key).
"""

from __future__ import annotations

from functools import lru_cache

from langchain_core.language_models import BaseChatModel

from backend.core.config import settings

SUPPORTED_PROVIDERS: tuple[str, ...] = ("mistral", "anthropic")


class LLMConfigurationError(RuntimeError):
    """Raised when the configured LLM provider cannot be initialized."""


def _require_key(value: str, env_name: str) -> str:
    if not value.strip():
        msg = f"{env_name} is not set. Add it to your .env file (see .env.example)."
        raise LLMConfigurationError(msg)
    return value


def _mistral_model_class() -> type[BaseChatModel]:
    """ChatMistralAI that reports the model id returned by the API, not the configured name.

    langchain-mistralai sets `model_name` in the response metadata to the configured model
    (e.g. the `mistral-large-latest` alias). The provenance of answers needs the exact model the
    provider says it used, which the API returns in the response's `model` field.
    """
    from langchain_core.outputs import ChatResult
    from langchain_mistralai import ChatMistralAI

    class ChatMistralAIWithModelId(ChatMistralAI):
        def _create_chat_result(self, response: dict) -> ChatResult:  # type: ignore[override]
            result = super()._create_chat_result(response)
            returned = response.get("model") if isinstance(response, dict) else None
            if isinstance(returned, str) and returned and result.llm_output is not None:
                result.llm_output["model_name"] = returned
                result.llm_output["model"] = returned
            return result

    return ChatMistralAIWithModelId


@lru_cache(maxsize=1)
def get_chat_model() -> BaseChatModel:
    """Return the configured chat model as a process-wide singleton."""
    provider = settings.LLM_PROVIDER

    if provider == "mistral":
        return _mistral_model_class()(
            model_name=settings.LLM_MODEL,
            api_key=_require_key(settings.MISTRAL_API_KEY, "MISTRAL_API_KEY"),
            temperature=settings.LLM_TEMPERATURE,
            timeout=settings.LLM_TIMEOUT_SECONDS,
            max_retries=3,
        )

    if provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(
            model=settings.LLM_MODEL,
            api_key=_require_key(settings.ANTHROPIC_API_KEY, "ANTHROPIC_API_KEY"),
            temperature=settings.LLM_TEMPERATURE,
            timeout=settings.LLM_TIMEOUT_SECONDS,
            max_retries=3,
            max_tokens=2048,
        )

    msg = f"Unsupported LLM_PROVIDER '{provider}'. Expected one of: {', '.join(SUPPORTED_PROVIDERS)}."
    raise LLMConfigurationError(msg)
