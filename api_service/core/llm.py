"""OpenAI-compatible client factory shared by API services."""

import os
from functools import lru_cache
from openai import AsyncOpenAI
from infra.config import settings


def get_title_model_name() -> str:
    """Resolve the API title model from the same provider profile as chat."""
    return (
        os.getenv("LLM_TITLE_MODEL")
        or os.getenv("LLM_CHAT_MODEL")
        or os.getenv("LLM_SUMMARY_MODEL")
        or os.getenv("LLM_MODEL")
        or "qwen-turbo"
    )


@lru_cache(maxsize=1)
def get_openai_client() -> AsyncOpenAI:
    """Return the cached `AsyncOpenAI` client.

    Prefer `LLM_API_KEY`, falling back to `DASHSCOPE_API_KEY`.
    """
    api_key = os.getenv("LLM_API_KEY") or settings.DASHSCOPE_API_KEY
    if not api_key:
        raise RuntimeError("LLM_API_KEY (or DASHSCOPE_API_KEY) is not set")
    base_url = os.getenv("LLM_BASE_URL") or settings.DASHSCOPE_BASE_URL
    return AsyncOpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=settings.DASHSCOPE_TIMEOUT,
    )
