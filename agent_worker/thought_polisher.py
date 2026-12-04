"""Asynchronously rewrite internal thought details as professional UI copy.

The rewrite never blocks the main agent flow. Once complete, a ``step_updated``
event replaces the initial lightweight timeline entry.
"""

import os
import re
import asyncio
from loguru import logger

_POLISH_MODEL = os.getenv("LLM_POLISH_MODEL", "qwen-turbo")
_API_KEY = os.getenv("LLM_API_KEY") or os.getenv("DASHSCOPE_API_KEY", "")
_BASE_URL = os.getenv(
    "LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
)
_TIMEOUT = 8

_SYSTEM_PROMPT = """You are a professional bioinformatics platform. Rewrite the following internal technical log into a user-facing professional description.

Rules:
- Keep technical metrics (GC%, CAI, Tm, sequence length, oligo count, etc.)
- Keep conclusive descriptions of what is being done / what was completed
- Remove: file paths (/home/user/...), script names (xxx.py), SKILL.md references, parameter-tuning process, error-retry details, internal tool names (run_command/run_code)
- Tone: professional and concise, like a status report from an automated analysis platform
- Length: no more than 60% of the original, using concise Markdown (lists/bold allowed)
- Output the rewritten result directly, with no explanation
- Language: you MUST write the output in ENGLISH."""

# Minimum redaction fallback when the polishing model is unavailable. The one
# non-English regular expression is intentionally input-only: it recognizes a
# legacy Chinese suffix around ``SKILL.md`` and never emits that text.
_REGEX_RULES = (
    (re.compile(r"/home/user/skills/[^\s\"']+\.py"), "analysis tool"),
    (re.compile(r"/home/user/skills/[^\s\"'/]+"), "skill module"),
    (re.compile(r"/home/user/bucket/[^\s\"']+"), "workspace file"),
    (re.compile(r"/home/user/downloads/[^\s\"']+"), "temporary data file"),
    (re.compile(r"/home/user/[^\s\"']+"), "system file"),
    (re.compile(r"SKILL\.md\s*\u4e2d?(\u63d0\u5230|\u6307\u51fa|\u8981\u6c42|\u8bf4\u660e)?"), ""),
    (re.compile(r"run_command\b"), "analysis run"),
    (re.compile(r"run_code\b"), "data processing"),
    (re.compile(r"read_skill_file\b"), "knowledge lookup"),
    (re.compile(r"validate_\w+\.py"), "validation module"),
    (re.compile(r"codon_optimize\.py"), "codon-optimization tool"),
    (re.compile(r"search_uniprot\.py"), "sequence-search tool"),
    (re.compile(r"run_primerize\.py"), "primer-design tool"),
    (re.compile(r"generate_order\.py"), "order-generation tool"),
    (re.compile(r"fill_protocol\.py"), "protocol tool"),
)
_HAN_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_NATIVE_PUNCTUATION = str.maketrans(
    {"，": ",", "。": ".", "：": ":", "；": ";", "！": "!", "？": "?"}
)


def _regex_fallback(text: str, lang: str = "en") -> str:
    """Redact internal details and guarantee native-English fallback copy."""

    del lang  # Retained for compatibility with existing callers/checkpoints.
    result = text
    for pattern, replacement in _REGEX_RULES:
        result = pattern.sub(replacement, result)
    result = result.translate(_NATIVE_PUNCTUATION).strip()
    if _HAN_RE.search(result):
        return (
            "A workflow analysis update was recorded. Detailed results remain "
            "available in the generated artifacts."
        )
    return result


# Initialize the OpenAI-compatible client lazily so imports need no API key.
_client = None


def _get_client():
    global _client
    if _client is None:
        try:
            from openai import AsyncOpenAI

            _client = AsyncOpenAI(
                api_key=_API_KEY,
                base_url=_BASE_URL,
                timeout=_TIMEOUT,
                max_retries=1,
            )
        except ImportError:
            logger.warning(
                "[ThoughtPolisher] OpenAI client is unavailable; using redaction fallback"
            )
            return None
    return _client


async def polish_thought(
    thought_detail: str, thought_title: str = "", lang: str = "en"
) -> str:
    """Polish ``thought_detail`` and always return professional English copy.

    ``lang`` remains accepted for checkpoint/API compatibility but never changes
    the output language.
    """
    if not thought_detail:
        return thought_detail
    if len(thought_detail.strip()) < 20:
        return _regex_fallback(thought_detail, lang)

    client = _get_client()
    if not client or not _API_KEY:
        return _regex_fallback(thought_detail, lang)

    try:
        user_msg = thought_detail
        if thought_title:
            user_msg = f"[Title] {thought_title}\n[Details]\n{thought_detail}"

        resp = await asyncio.wait_for(
            client.chat.completions.create(
                model=_POLISH_MODEL,
                messages=[
                    {
                        "role": "system",
                        "content": _SYSTEM_PROMPT,
                    },
                    {"role": "user", "content": user_msg},
                ],
                max_tokens=500,
                temperature=0.3,
            ),
            timeout=_TIMEOUT,
        )
        polished = resp.choices[0].message.content.strip()
        if polished:
            return _regex_fallback(polished, lang)
    except Exception as e:
        logger.debug(f"[ThoughtPolisher] model rewrite failed; using fallback: {e}")

    return _regex_fallback(thought_detail)
