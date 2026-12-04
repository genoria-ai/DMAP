"""Shared sanitizer for user-facing agent copy (step timeline + review cards).

Strips runtime-internal vocabulary and raw error signatures so a non-technical
user never sees tool names, exit codes, provider error JSON, or contract/guard
jargon. Used by both the step-timeline emitter (event_dispatcher) and the
review-payload sanitizer (nodes/tools).
"""

from __future__ import annotations

import re
from typing import Any

# ``\b`` is unreliable here because Python treats CJK characters as word
# characters. These lookarounds match internal tokens next to any non-identifier
# character without corrupting a longer English word.
_L = r"(?<![A-Za-z0-9_])"
_R = r"(?![A-Za-z0-9_])"

# Every replacement is native English. Non-English text in patterns exists only
# to recognize legacy runtime copy and can never become output.
USER_FACING_TEXT_REPLACEMENTS = (
    (re.compile(_L + r"DBTL\s+review[_-]?gate" + _R, re.IGNORECASE), "current quality-check result"),
    (re.compile(_L + r"review[_-]?gate" + _R, re.IGNORECASE), "review condition"),
    (re.compile(_L + r"DBTL" + _R, re.IGNORECASE), "iterative optimization"),
    (re.compile(_L + r"validator\s*\u8fd4\u56de\s*fail" + _R, re.IGNORECASE), "automated check failed"),
    (re.compile(_L + r"validated\s*\u8fd4\u56de\s*fail" + _R, re.IGNORECASE), "automated check failed"),
    (re.compile(_L + r"validator" + _R, re.IGNORECASE), "automated check"),
    (re.compile(_L + r"validation" + _R, re.IGNORECASE), "quality check"),
    (re.compile(_L + r"request_expert_review" + _R, re.IGNORECASE), "human confirmation"),
    (re.compile(_L + r"run_command" + _R, re.IGNORECASE), "analysis run"),
    (re.compile(_L + r"run_code" + _R, re.IGNORECASE), "data processing"),
    (re.compile(_L + r"read_skill_file" + _R, re.IGNORECASE), "read capability notes"),
    (re.compile(_L + r"SKILL\.md" + _R, re.IGNORECASE), "capability notes"),
    (re.compile(_L + r"skills?" + _R, re.IGNORECASE), "capability"),
    (re.compile(r"\u5f53\u524d\s*CAI\s*\u672a\u8fbe\u6807[。.]?", re.IGNORECASE), "the current CAI target was not met."),
    (re.compile(r"\u975e\u683c\u5f0f\u6216\u53c2\u6570\u8c03\u6574\u53ef\u89e3\u51b3"), "cannot be resolved by formatting or parameter changes alone"),
    (re.compile(r"\u5e94?\u8bf7\u6c42\u4e13\u5bb6/\u7528\u6237\u51b3\u7b56\u4e0b\u4e00\u6b65"), "the next step requires user or expert confirmation"),
    (re.compile(r"\u786e\u8ba4\u7ee7\u7eed"), "Approve and continue"),
    (re.compile(r"\u540e\u7ee7\u7eed"), "before continuing"),
    (re.compile(r"\{[^{}]*\"(?:status|provider|error|error_type|fallback_allowed)\"[^{}]*\}"), "external tool returned an error"),
    (re.compile(r"NCBI\s*E-?utilities\s*returned[^。\n]*", re.IGNORECASE), "external sequence database temporarily unavailable"),
    (re.compile(_L + r"rate[\s_-]?limit(?:er|ing)?(?:/abuse)?\s*(?:page)?", re.IGNORECASE), "temporarily unavailable"),
    (re.compile(r"abuse\s*page", re.IGNORECASE), "temporarily unavailable"),
    (re.compile(r"(?:\u56e0\s*)?IP\s*\u9650\u6d41(?:\u88ab?\u5c01\u7981)?"), "external database temporarily unavailable"),
    (re.compile(r"\u88ab\u5c01\u7981"), "temporarily unavailable"),
    (re.compile(_L + r"fallback_allowed" + _R + r"\s*[=:：]?\s*(?:true|false)?", re.IGNORECASE), ""),
    (
        re.compile(
            _L
            + r"(?:non[\s_-]*)?retryable"
            + _R
            + r"\s*[=:：]?\s*(?:true|false)?",
            re.IGNORECASE,
        ),
        "",
    ),
    (re.compile(_L + r"exit_code" + _R + r"\s*[=:：]?\s*-?\d+", re.IGNORECASE), ""),
    (re.compile(r"\u5206\u6790\u6267\u884c\u5931\u8d25[：:]\s*usage:[^\n]*", re.IGNORECASE), "the analysis run needs corrected parameters before retrying"),
    (re.compile(r"analysis run failed[：:]\s*usage:[^\n]*", re.IGNORECASE), "the analysis run needs corrected parameters before retrying"),
    (re.compile(_L + r"execution[_\s-]?contract" + _R, re.IGNORECASE), "execution spec"),
    (re.compile(_L + r"runtime\s*guard" + _R, re.IGNORECASE), "runtime constraint"),
)
_USER_FACING_TEXT_REPLACEMENTS_EN = USER_FACING_TEXT_REPLACEMENTS
_HAN_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_NATIVE_PUNCTUATION = str.maketrans(
    {
        "，": ",",
        "。": ".",
        "：": ":",
        "；": ";",
        "！": "!",
        "？": "?",
        "（": "(",
        "）": ")",
        "、": ", ",
        "“": '"',
        "”": '"',
        "‘": "'",
        "’": "'",
    }
)


def sanitize_user_facing_text(
    text: str,
    *,
    brand: bool = False,
    lang: str = "en",
    fallback: str = "Workflow update available.",
) -> str:
    """Replace runtime jargon and guarantee native-English user-facing copy.

    ``lang`` is retained for stable checkpoint/caller compatibility. Both legacy
    locale values now produce English. If untranslatable legacy prose remains,
    the caller-supplied professional fallback is returned rather than leaking a
    mixed-language UI string.

    When `brand=True`, also rebrand the standalone display token "AIO" ->
    "AlphaTool" (the product name shown to users). This is opt-in so it can be
    skipped for internal data VALUES like `device_target: "AIO"` that downstream
    logic keys on — only human-readable copy should be rebranded.
    """
    del lang
    result = str(text)
    for pattern, replacement in _USER_FACING_TEXT_REPLACEMENTS_EN:
        result = pattern.sub(replacement, result)
    result = result.translate(_NATIVE_PUNCTUATION)
    if brand:
        result = _BRAND_RE.sub("AlphaTool", result)
    if _HAN_RE.search(result):
        return fallback
    return result


def contains_han(text: Any) -> bool:
    """Return whether text contains CJK copy that must not reach the UI."""

    return bool(_HAN_RE.search(str(text)))


# Standalone display token "AIO" (not part of an identifier like AIODevice /
# aio_device). Case-sensitive so lowercase internal identifiers are never hit.
_BRAND_RE = re.compile(r"(?<![A-Za-z0-9_])AIO(?![A-Za-z0-9_])")


def rebrand_aio(text: str) -> str:
    """Rebrand only the standalone display token AIO -> AlphaTool (no jargon
    stripping). Use for copy that should keep its technical wording, like Todo
    descriptions."""
    return _BRAND_RE.sub("AlphaTool", str(text))
