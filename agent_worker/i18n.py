"""Native-English runtime copy with stable legacy locale compatibility.

``AgentState.response_language`` still accepts ``"zh" | "en"`` so existing
checkpoints and API payloads remain valid. All user-facing output is English.
This module provides:

- ``detect_language(text)``  — cheap CJK-ratio heuristic (no LLM call).
- ``normalize_language(v)``  — coerce any hint to a supported code.
- ``language_directive(lang)`` — the mandatory English-output instruction
  appended to agent prompts.
- ``t(key, lang, **params)`` — static message catalog lookup with ``{param}``
  interpolation, for DETERMINISTIC backend strings (preflight clarification
  cards, review-option labels, review-card titles, lifecycle messages).

INVARIANT: only DISPLAY text is translated. Machine keys — option ``value``/id,
``context``/``phase_id``/``review_type``, tool names, file paths, gene/accession
names — are stable English-ish routing keys and MUST NOT be translated.
"""

from __future__ import annotations

import re
from typing import Any

SUPPORTED_LANGUAGES = ("zh", "en")
DEFAULT_LANGUAGE = "en"

# CJK Unified Ideographs (+ common extensions) — enough to tell zh from en.
_CJK_RE = re.compile(
    r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U0002ffff]"
)
# "word" characters we count as language-bearing for the ratio denominator.
_ALNUM_RE = re.compile(r"[A-Za-z]")


def normalize_language(value: Any) -> str:
    """Coerce any language hint (locale string, code, None) to a supported code."""
    s = str(value or "").strip().lower()
    if not s:
        return DEFAULT_LANGUAGE
    if s.startswith("zh") or s in {"cn", "chinese", "\u4e2d\u6587"}:
        return "zh"
    if s.startswith("en") or s in {"english", "\u82f1\u6587", "\u82f1\u8bed"}:
        return "en"
    return DEFAULT_LANGUAGE


def detect_language(text: str | None) -> str:
    """Detect the user's language from their message.

    Heuristic: Chinese users' messages carry CJK characters (even when they name
    a gene in Latin letters); English users' messages carry essentially none. So:
    any meaningful CJK presence → "zh", otherwise "en".
    """
    s = str(text or "")
    cjk = len(_CJK_RE.findall(s))
    if cjk == 0:
        return "en"
    latin = len(_ALNUM_RE.findall(s))
    # A couple of CJK chars, or CJK making up a non-trivial share of the letters,
    # means the user is writing Chinese.
    if cjk >= 2 or cjk >= max(1, int(0.1 * (cjk + latin))):
        return "zh"
    return "en"


def has_language_signal(text: str | None) -> bool:
    """Whether a message carries a real natural-language signal worth (re)detecting.

    Resume/feedback turns are often a ``{"answers": ...}`` JSON payload or a short
    machine token ("approved", "switch_l29345") that has NO language — re-detecting
    on those would wrongly flip a Chinese user's run to English. Those return False
    so the caller keeps the already-detected run language.
    """
    s = str(text or "").strip()
    if not s or s[0] in "{[":
        return False
    if _CJK_RE.search(s):
        return True
    # Natural-language English needs a few real words (not one token / an id).
    return len(re.findall(r"[A-Za-z]{2,}", s)) >= 3


def language_directive(lang: str) -> str:
    """Return the mandatory English-output instruction for every supported locale."""

    # Keep accepting the stable zh/en locale contract, but the product's native
    # runtime language is now English. Chinese input may still be detected for
    # intent routing; it must not make generated artifacts or UI copy bilingual.
    normalize_language(lang)
    return (
        "\n\n[OUTPUT LANGUAGE — MANDATORY] Write every user-facing value in polished, "
        "professional ENGLISH: thoughts, Todo names/descriptions, step summaries, final "
        "answers, clarification questions, and option labels.\n"
        "This also applies to every deliverable and file, including manual/device SOPs, "
        "protocol Markdown, handoff notes, design reports, and all human-readable text in "
        "generated code (comments, section titles, docstrings, logs, and labels). Translate "
        "legacy non-English templates before emitting them.\n"
        "Do not translate machine identifiers: tool names, code/variable/function names, "
        "SDK/API calls, JSON keys, file paths, gene/accession names, DNA/protein sequences, "
        "or enzyme names.\n"
        "[REAL NAMES — NO PLACEHOLDERS] When concrete gene/sample names are known (for "
        "example gfp, drfp583, or unag), use them in all user-facing text and file lists. "
        "Never emit literal placeholders such as {gene}, {gene_name}, or {gene_slug}, or "
        "instructions to replace them. Expand internal filename templates to real, "
        "clickable artifact names."
    )


# ---------------------------------------------------------------------------
# Static message catalog for deterministic backend user-facing strings. Legacy
# "zh" keys are populated from the English entries below for checkpoint/test
# shape compatibility; ``t()`` always selects polished English copy. Machine
# keys remain unchanged.
# ---------------------------------------------------------------------------
MESSAGES: dict[str, dict[str, str]] = {
    # ---- Review-card metadata (interrupt_events.build_review_metadata) --------
    "review.expert.title": {"en": "Expert review"},
    "review.expert.approve": {"en": "Approve and continue"},
    "review.expert.reject": {"en": "Submit changes"},
    "review.clarify.title": {"en": "More information needed"},
    "review.clarify.approve": {"en": "Submit and continue"},
    "review.clarify.reject": {"en": "Add information"},
    "review.biosafety.title": {"en": "Biosafety confirmation"},
    "review.biosafety.approve": {"en": "Confirm and continue"},
    "review.biosafety.reject": {"en": "Reject with reason"},
    "review.plan.title": {"en": "Plan confirmation"},
    "review.plan.approve": {"en": "Approve and run"},
    "review.plan.reject": {"en": "Suggest changes"},

    # ---- Biosafety planner step (nodes/planner_agent._biosafety_planner_step) --
    "biosafety.blocked.title": {"en": "Biosafety block"},
    "biosafety.blocked.detail": {
        "en": "The contextual assessment found that this request would directly and materially enable biological harm to humans. The system will not generate execution-enabling outputs for this run.",
    },
    "biosafety.blocked.summary": {
        "en": "Execution-type planning stopped for biosafety reasons",
    },
    "biosafety.confirm.title": {"en": "Biosafety confirmation required"},
    "biosafety.confirm.detail": {
        "en": "The contextual assessment found a concrete, non-trivial increase in practical human-harm capability. Expert confirmation is required before execution continues.",
    },
    "biosafety.confirm.summary": {"en": "Awaiting biosafety confirmation"},
    "biosafety.clarify.title": {"en": "Safety context needed"},
    "biosafety.clarify.detail": {
        "en": "One risk-relevant fact is genuinely missing. Answer the specific question so the contextual assessment can be completed."
    },
    "biosafety.clarify.summary": {"en": "Awaiting risk-relevant context"},

    # ---- User-action bubble text (user_action_events.summarize_user_action) ----
    "action.expert.approved": {"en": "Expert review approved"},
    "action.suggest": {"en": "Suggested changes: {fb}"},
    "action.replied": {"en": "Replied: {value}"},
    "action.biosafety.approved": {"en": "Biosafety boundaries confirmed"},
    "action.biosafety.rejected": {"en": "Not approved to continue: {fb}"},
    "action.clarify.skipped": {"en": "Use defaults (skip clarification)"},
    "action.clarify.submitted_raw": {"en": "Submitted: {value}"},
    "action.clarify.submitted_default": {"en": "Clarification submitted"},
    "action.clarify.pair": {"en": "{title}: {value}"},
    "action.plan.approved": {"en": "Approve and run this plan"},

    # ---- Todo scheduling / execution display (nodes) --------------------------
    "task.start": {"en": "Starting: {name}"},
    "review.todo_fallback": {"en": "the current todo"},
    "task.stopped_disallowed_tools": {
        "en": "{name} stopped: this round the model only tried to call disallowed tools: {blocked}. The tools allowed for this task are: {allowed}. This error is not auto-retryable, so the task was terminated to avoid repeated execution.",
    },
    "task.tools_none": {"en": "none"},
    "task.tools_unknown": {"en": "unknown tools"},    "task.completed_confirm": {"en": "{name} is complete; please confirm to continue."},
    # ---- Tool-run result summaries (nodes/tools) shown in the progress panel ---
    "toolsum.analysis_failed": {"en": "Analysis run failed: {error}"},
    "toolsum.analysis_failed_plain": {"en": "Analysis run failed."},
    "toolsum.analysis_done": {"en": "Analysis complete: {summary}"},
    "toolsum.data_failed": {"en": "Data processing failed: {error}"},
    "toolsum.data_failed_plain": {"en": "Data processing failed."},
    "toolsum.data_done": {"en": "Data processing complete: {summary}"},
    "toolsum.data_done_plain": {"en": "Data processing complete."},
    "toolsum.step_failed": {"en": "The current execution step failed: {error}"},
    "toolsum.step_failed_plain": {"en": "The current execution step failed."},
    "toolsum.skill_load_failed": {"en": "Failed to load the execution spec; please check the current stage configuration."},
    "toolsum.skill_loaded": {"en": "Loaded the execution spec for the current stage."},
    "toolsum.analysis_done_data": {"en": "Completed data analysis for the current stage."},
    "toolsum.analysis_done_generic": {"en": "Completed the analysis run for the current stage."},
    "toolsum.download_done": {"en": "Prepared the input files needed for the current stage."},
    "toolsum.upload_done": {"en": "Saved the result files produced in the current stage."},
    "toolsum.review_done": {"en": "The current stage has produced review content; awaiting user or expert confirmation."},
    "toolsum.step_done": {"en": "The current execution step is complete."},

    # ---- Lifecycle interrupt messages (worker_lifecycle) --------------------
    "lifecycle.review_abandoned": {
        "en": "This review card was left unanswered for a long time, so the task was "
        "automatically closed. To continue, just click any original button on the review "
        "card (approve/reject/feedback) — the task resumes in place, no need to start over.",
    },
    # B2/B3 planner step copy: deterministic messages use i18n and replanning
    # loop diagnostics remain internal.
    "planner.unsupported_plan_tool": {
        "en": "Ignored unsupported planning-phase tool call: {tool}",
    },
    "planner.clarification_waiting": {
        "en": "Clarification: waiting for your answers to {count} question(s)",
    },
    "planner.replanning": {
        "en": "Refining the plan…",
    },
    "lifecycle.review_expiring_soon": {
        "en": "Heads-up: this review card has been waiting for a long time. If it stays "
        "unanswered, the system will close it in about {hours} hour(s). Please use the "
        "approve/reject/feedback buttons on the card soon; even after it is closed you "
        "can still resume in place via the same card buttons.",
    },
    "lifecycle.worker_lost": {
        "en": "The run was interrupted: the execution process exited before writing its "
        "final state, so the task was closed automatically. Type \"continue\" and the "
        "system will resume from this conversation and the files already generated.",
    },

    # ---- Device delivery (device_delivery) ---------------------------------
    "device.no_endpoint": {
        "en": "No AlphaTool device endpoint configured.",
    },

    # ---- Fallback summary (nodes/summary) ----------------------------------
    "summary.stage_done": {"en": "This stage is complete."},
    "summary.completed": {"en": "Completed: {names}."},
    "summary.next": {"en": "Next: {next_name}."},
    "summary.stage_failed": {
        "en": "The current workflow did not complete.",
    },
    "summary.failed_detail": {
        "en": "Failed step: {name}.",
    },
    "summary.stage_incomplete": {
        "en": "The current workflow stopped before all required steps completed.",
    },
    "summary.incomplete_detail": {
        "en": "Incomplete step: {name}.",
    },
    "summary.unnamed_task": {"en": "unnamed task"},
    "summary.next_stage": {"en": "next stage"},

    # ---- Chat node (nodes/chat) --------------------------------------------
    "chat.off_topic": {
        "en": "This request is outside biology, medicine, and bioinformatics. Please ask a "
        "biology-related question, or describe the bioinformatics task you'd like me to run.",
    },

}

# Preserve the stable catalog shape for checkpoint and test compatibility while
# ensuring both locale codes resolve to native-English copy.
for _message_entry in MESSAGES.values():
    _message_entry.setdefault("zh", _message_entry.get("en", ""))


def t(key: str, lang: str | None = None, /, **params: Any) -> str:
    """Look up native-English display copy and interpolate ``{param}`` fields.

    ``lang`` remains accepted because it is part of the stable runtime contract,
    while display output is deliberately English for every locale.
    """
    normalize_language(lang)
    entry = MESSAGES.get(key)
    if not entry:
        return key
    template = entry.get("en") or key
    if params:
        try:
            return template.format(**params)
        except (KeyError, IndexError, ValueError):
            return template
    return template
