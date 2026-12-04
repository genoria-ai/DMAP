"""Interrupt payload normalization for frontend SSE consumers."""

from __future__ import annotations

import copy
import re
from pathlib import PurePosixPath
from typing import Any

from agent_worker.event_payloads import todo_to_dict
from agent_worker.i18n import t
from contracts.events import sanitize_public_plan_provenance


# This marker is attached only at the opaque, runtime-hydrated vector-review
# boundary.  Model-authored review payloads lose it during user-facing payload
# sanitization, so it cannot promote an arbitrary artifact into the public
# approval contract.
TRUSTED_REVIEW_ARTIFACT_MARKER = "_trusted_review_artifact_binding"
_SHA256_ARTIFACT_RE = re.compile(r"sha256:[0-9a-f]{64}", re.IGNORECASE)


def _trusted_vector_review_artifact(interrupt_value: Any) -> dict[str, Any] | None:
    """Return the runtime-authenticated vector review artifact, if present."""

    if not isinstance(interrupt_value, dict):
        return None
    if interrupt_value.get(TRUSTED_REVIEW_ARTIFACT_MARKER) is not True:
        return None
    if str(interrupt_value.get("review_type") or "").strip().lower() != (
        "vector_frame_review"
    ):
        return None
    artifact = interrupt_value.get("artifact")
    if not isinstance(artifact, dict):
        return None
    path = str(artifact.get("path") or "").strip()
    sha256 = str(artifact.get("sha256") or "").strip()
    payload_sha256 = str(artifact.get("payload_sha256") or "").strip()
    if (
        str(artifact.get("role") or "").strip() != "vector_frame_review_payload"
        or not path.startswith("/home/user/bucket/")
        or ".." in PurePosixPath(path).parts
        or _SHA256_ARTIFACT_RE.fullmatch(sha256) is None
        or _SHA256_ARTIFACT_RE.fullmatch(payload_sha256) is None
    ):
        return None
    return copy.deepcopy(artifact)


def build_review_metadata(
    interrupt_type: str,
    interrupt_value: dict | str | None = None,
    lang: str = "zh",
) -> dict:
    """Build a canonical UI review descriptor for every interrupt flavor."""
    review_type = ""
    if isinstance(interrupt_value, dict):
        review_type = str(
            interrupt_value.get("review_type")
            or (interrupt_value.get("clarification") or {}).get("review_type")
            or ""
        )

    if interrupt_type == "expert_review":
        return {
            "kind": "expert_review",
            "review_type": review_type or "generic",
            "title": t("review.expert.title", lang),
            "submit_label": t("review.expert.approve", lang),
            "feedback_label": t("review.expert.reject", lang),
        }
    if interrupt_type == "clarification":
        return {
            "kind": "clarification",
            "review_type": review_type or None,
            "title": t("review.clarify.title", lang),
            "submit_label": t("review.clarify.approve", lang),
            "feedback_label": t("review.clarify.reject", lang),
        }
    if interrupt_type == "biosafety_confirmation":
        return {
            "kind": "biosafety_confirmation",
            "review_type": review_type or None,
            "title": t("review.biosafety.title", lang),
            "submit_label": t("review.biosafety.approve", lang),
            "feedback_label": t("review.biosafety.reject", lang),
        }
    return {
        "kind": "plan_review",
        "review_type": review_type or None,
        "title": t("review.plan.title", lang),
        "submit_label": t("review.plan.approve", lang),
        "feedback_label": t("review.plan.reject", lang),
    }


def build_interrupt_event_payload(
    interrupt_value: Any,
    current_todos: list[Any],
    current_todo_id: str | None,
    lang: str = "zh",
    plan_provenance: dict[str, Any] | None = None,
) -> dict:
    """Normalize LangGraph interrupt values into the frontend event contract."""

    todos_payload = [todo_to_dict(t) for t in current_todos]

    if isinstance(interrupt_value, dict) and (
        "review_type" in interrupt_value
        or interrupt_value.get("interrupt_type") == "expert_review"
    ):
        review_type = interrupt_value.get("review_type", "")
        trusted_artifact = _trusted_vector_review_artifact(interrupt_value)
        raw_data = interrupt_value.get("data", {})
        data = copy.deepcopy(raw_data) if isinstance(raw_data, dict) else raw_data
        if isinstance(data, dict) and review_type == "vector_frame_review":
            if trusted_artifact is not None:
                # ReviewLayout consumes only event.data, while the transport
                # contract and E2E verifier also retain the explicit top-level
                # binding. Both positions refer to the same authenticated file.
                data["artifact"] = copy.deepcopy(trusted_artifact)
            else:
                # Never let a model-authored data.artifact masquerade as the
                # deterministic vector-frame review-file binding.
                candidate = data.get("artifact")
                if (
                    isinstance(candidate, dict)
                    and str(candidate.get("role") or "").strip()
                    == "vector_frame_review_payload"
                ):
                    data.pop("artifact", None)
        payload = {
            "interrupt_type": "expert_review",
            "todo_id": interrupt_value.get("todo_id") or current_todo_id,
            "review_type": review_type,
            "summary": interrupt_value.get("summary", ""),
            "reasoning": interrupt_value.get("reasoning", ""),
            "data": data,
            "options": interrupt_value.get("options", []),
            "description": interrupt_value.get("summary", "Expert review required."),
            "current_plan": todos_payload,
            "review": build_review_metadata("expert_review", interrupt_value, lang),
            "resumable": True,
        }
        if trusted_artifact is not None:
            payload["artifact"] = trusted_artifact
        return payload

    if (
        isinstance(interrupt_value, dict)
        and interrupt_value.get("type") == "biosafety_confirmation"
    ):
        return {
            "interrupt_type": "biosafety_confirmation",
            "todo_id": interrupt_value.get("todo_id") or current_todo_id,
            "description": interrupt_value.get(
                "description",
                "Biosafety confirmation required.",
            ),
            "biosafety": interrupt_value.get("biosafety", {}),
            "options": interrupt_value.get("options", []),
            "current_plan": todos_payload,
            "review": build_review_metadata("biosafety_confirmation", interrupt_value, lang),
            "resumable": True,
        }

    if isinstance(interrupt_value, dict) and interrupt_value.get("type") == "clarification":
        return {
            "interrupt_type": "clarification",
            "todo_id": current_todo_id,
            "description": interrupt_value.get(
                "description",
                "Please clarify your requirements.",
            ),
            "clarification": interrupt_value.get("clarification", {}),
            "current_plan": todos_payload,
            "review": build_review_metadata("clarification", interrupt_value, lang),
            "resumable": True,
        }

    description = "Please review the proposed plan."
    if isinstance(interrupt_value, dict):
        description = interrupt_value.get("description", description)
    elif isinstance(interrupt_value, str):
        description = interrupt_value

    return {
        "interrupt_type": "human_review_required",
        "todo_id": current_todo_id,
        "description": description,
        "current_plan": todos_payload,
        "plan_provenance": sanitize_public_plan_provenance(plan_provenance),
        "review": build_review_metadata("human_review_required", interrupt_value, lang),
        "resumable": True,
    }
