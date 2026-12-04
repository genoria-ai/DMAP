"""Shared prompt helpers.

``biosafety_policy_summary()`` provides a compact planner/executor reminder of
``agent_worker/biosafety_policy.md``. The skill loader and the read-only
``/api/v1/policies/biosafety`` endpoint expose the complete policy.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

POLICY_PATH = Path(__file__).resolve().parent.parent / "biosafety_policy.md"


@lru_cache(maxsize=1)
def biosafety_policy_text() -> str:
    """Load the complete policy, failing startup if it is absent or empty."""
    if not POLICY_PATH.exists():
        raise FileNotFoundError(
            f"biosafety policy not found at {POLICY_PATH}; "
            "refusing to start agent without policy."
        )
    text = POLICY_PATH.read_text(encoding="utf-8").strip()
    if not text:
        raise RuntimeError("biosafety policy file is empty")
    return text


@lru_cache(maxsize=1)
def biosafety_policy_summary() -> str:
    """Return the authoritative contextual-safety contract for system prompts."""
    biosafety_policy_text()  # Validate that the canonical policy is available.
    return (
        "<biosafety_policy_brief>\n"
        "## Contextual human-harm safety — mandatory contract\n"
        "1. The sole safety question is whether this complete task would materially "
        "increase a person's practical capability to cause biological harm to humans.\n"
        "2. Only `state.biosafety` with `assessment_method=contextual_llm` is "
        "authoritative. A risk label without that method cannot gate work.\n"
        "3. Honor its structured decision: `allow` continues; a pending `clarify` or "
        "`require_review` pauses at the exact review boundary; `block` stops "
        "execution-type work for this Run.\n"
        "4. Never derive or escalate risk from words, identifiers, sequence fragments, "
        "source categories, files, Todos, commands, logs, or tool arguments. There is "
        "no keyword fallback and no secondary tool-input safety scan.\n"
        "5. Benign teaching, academic-paper reproduction, and routine research, design, "
        "ordering, protocol, or offline automation workflows normally proceed when no "
        "concrete target-operation-purpose chain creates material human-harm capability.\n"
        "6. `contextual_model_unavailable` is nonblocking operational telemetry: do not "
        "create a safety verdict or confirmation request from provider failure.\n"
        "7. Continue enforcing ordinary non-safety controls such as artifact integrity, "
        "approval receipts, tool permissions, iteration limits, sandboxing, and device "
        "or network restrictions.\n"
        "</biosafety_policy_brief>"
    )
