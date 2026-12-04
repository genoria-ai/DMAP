"""Resume/user-action event summarization helpers."""

from __future__ import annotations

import json
from typing import Any, Mapping

from agent_worker.i18n import normalize_language, t
from agent_worker.review_decision import (
    review_decision_action_id,
    review_decision_is_approved,
)
from agent_worker.skill_interaction_contract import (
    SkillInteractionContractError,
    validate_skill_selection_response,
)


def _validated_declared_selection_action(
    interrupt_value: dict | str | None,
    response: Any,
) -> tuple[dict[str, Any], int] | None:
    """Validate a typed selection against the exact card shown to the user.

    User-action events are transcript evidence, not scientific authority, but
    they still must preserve the exact structured response. Deriving the action
    from the bound Skill contract keeps new selection interactions from being
    downgraded to opaque ``decision=other`` merely because their static decision
    identifier differs from an older hard-coded one.
    """

    if not isinstance(interrupt_value, Mapping) or not isinstance(response, Mapping):
        return None
    data = interrupt_value.get("data")
    if not isinstance(data, Mapping):
        return None
    binding = data.get("interaction_contract")
    if not isinstance(binding, Mapping):
        return None
    try:
        validated = validate_skill_selection_response(binding, data, response)
    except SkillInteractionContractError:
        return None
    payload = validated.get("payload")
    selected_rows = validated.get("selected_rows")
    if not isinstance(payload, Mapping) or not isinstance(selected_rows, list):
        return None
    return dict(payload), len(selected_rows)


def _declared_system_approval_actions(
    interrupt_value: dict | str | None,
) -> set[str]:
    if not isinstance(interrupt_value, dict):
        return set()
    contract = interrupt_value.get("decision_contract")
    if not isinstance(contract, dict) or contract.get("schema_version") != (
        "system_review_action_contract.v1"
    ):
        return set()
    actions = contract.get("approval_action_ids")
    if not isinstance(actions, list):
        return set()
    return {
        action.strip()
        for action in actions
        if isinstance(action, str) and action.strip()
    }


def _declared_clarification_action_effect(
    clarification: dict,
    response: object,
) -> tuple[str | None, str | None]:
    action_id = review_decision_action_id(response)
    actions = clarification.get("actions")
    if not action_id or not isinstance(actions, list):
        return None, None
    matches = [
        action
        for action in actions
        if isinstance(action, dict)
        and str(action.get("id") or "").strip() == action_id
    ]
    if len(matches) != 1:
        return None, None
    effect = str(matches[0].get("effect") or "").strip()
    return action_id, effect


def summarize_user_action(
    interrupt_value: dict | str | None,
    resume_value: str,
    lang: str = "zh",
) -> tuple[str, str, dict]:
    """Summarize a resume action as transcript-ready text."""

    lang = normalize_language(lang)

    # expert_review
    if isinstance(interrupt_value, dict) and (
        "review_type" in interrupt_value
        or interrupt_value.get("interrupt_type") == "expert_review"
    ):
        try:
            structured_response = (
                json.loads(resume_value) if isinstance(resume_value, str) else None
            )
        except (TypeError, ValueError):
            structured_response = None
        if (
            isinstance(structured_response, dict)
            and set(structured_response)
            == {
                "decision",
                "review_type",
                "selected_candidate_id",
            }
            and structured_response.get("decision")
            == "vector_candidate_selected"
            and structured_response.get("review_type") == "vector_selection"
            and isinstance(structured_response.get("selected_candidate_id"), str)
            and structured_response["selected_candidate_id"].strip()
        ):
            candidate_id = structured_response["selected_candidate_id"].strip()
            return (
                "expert_review",
                t(
                    "action.replied",
                    lang,
                    value=f"Selected vector candidate {candidate_id}",
                ),
                {
                    "decision": "vector_candidate_selected",
                    "review_type": "vector_selection",
                    "selected_candidate_id": candidate_id,
                },
            )
        declared_selection = _validated_declared_selection_action(
            interrupt_value,
            structured_response,
        )
        if declared_selection is not None:
            payload, selected_count = declared_selection
            review_type = str(payload.get("review_type") or "").strip()
            subject = (
                "sequence candidate(s)"
                if review_type == "sequence_selection"
                else "item(s)"
            )
            return (
                "expert_review",
                t(
                    "action.replied",
                    lang,
                    value=f"Selected {selected_count} {subject}",
                ),
                payload,
            )
        if (
            isinstance(structured_response, dict)
            and structured_response.get("decision") == "candidate_selected"
            and structured_response.get("review_type")
            in (None, "", "sequence_selection")
            and isinstance(structured_response.get("selected_candidates"), list)
        ):
            selected = structured_response["selected_candidates"]
            display_text = str(structured_response.get("display_text") or "").strip()
            summary = display_text or t(
                "action.replied",
                lang,
                value=f"Selected {len(selected)} sequence candidate(s)",
            )
            return (
                "expert_review",
                summary,
                {
                    "decision": "candidate_selected",
                    "review_type": "sequence_selection",
                    "selected_candidates": selected,
                },
            )
        if review_decision_is_approved(
            resume_value,
            review_card=interrupt_value,
        ):
            return "expert_review", t("action.expert.approved", lang), {"decision": "approved"}
        if isinstance(resume_value, str) and resume_value.startswith("feedback:"):
            fb = resume_value[len("feedback:"):].strip()
            return (
                "expert_review",
                t("action.suggest", lang, fb=fb),
                {"decision": "rejected", "feedback": fb},
            )
        return (
            "expert_review",
            t("action.replied", lang, value=resume_value),
            {"decision": "other", "feedback": resume_value},
        )

    # biosafety_confirmation
    if (
        isinstance(interrupt_value, dict)
        and (
            interrupt_value.get("type") == "biosafety_confirmation"
            or interrupt_value.get("interrupt_type") == "biosafety_confirmation"
        )
    ):
        if review_decision_is_approved(
            resume_value,
            review_card=interrupt_value,
            allowed_action_ids=_declared_system_approval_actions(
                interrupt_value
            ),
        ):
            return (
                "biosafety_confirmation",
                t("action.biosafety.approved", lang),
                {"decision": "approved"},
            )
        if isinstance(resume_value, str) and resume_value.startswith("feedback:"):
            fb = resume_value[len("feedback:"):].strip()
            return (
                "biosafety_confirmation",
                t("action.biosafety.rejected", lang, fb=fb),
                {"decision": "rejected", "feedback": fb},
            )
        return (
            "biosafety_confirmation",
            t("action.replied", lang, value=resume_value),
            {"decision": "other", "feedback": resume_value},
        )

    # clarification
    if isinstance(interrupt_value, dict) and (
        interrupt_value.get("type") == "clarification"
        or interrupt_value.get("interrupt_type") == "clarification"
    ):
        clarification = interrupt_value.get("clarification") or {}
        questions = clarification.get("questions") or []
        try:
            parsed = json.loads(resume_value)
            parsed = parsed if isinstance(parsed, dict) else None
        except Exception:
            parsed = None
        action_id, action_effect = _declared_clarification_action_effect(
            clarification,
            parsed if parsed is not None else resume_value,
        )
        if action_effect in {"skip", "use_defaults"}:
            return (
                "clarification",
                t("action.clarify.skipped", lang),
                {"skipped": True, "action": action_id},
            )
        if parsed is None or not isinstance(parsed.get("answers"), dict):
            return (
                "clarification",
                t("action.clarify.submitted_raw", lang, value=resume_value[:80]),
                {"raw": resume_value},
            )
        answers = parsed["answers"]

        parts: list[str] = []
        for q in questions:
            qid = q.get("id")
            if qid not in answers:
                continue
            ans_value = answers[qid]
            q_title = q.get("title") or qid
            opts = {o.get("value"): o.get("label") for o in (q.get("options") or [])}

            if isinstance(ans_value, list):
                labels = [opts.get(v, v) for v in ans_value]
                parts.append(t("action.clarify.pair", lang, title=q_title, value=" / ".join(labels)))
            elif ans_value is None or ans_value == "":
                continue
            else:
                parts.append(
                    t("action.clarify.pair", lang, title=q_title, value=opts.get(ans_value, ans_value))
                )

        summary = " · ".join(parts) if parts else t("action.clarify.submitted_default", lang)
        return "clarification", summary, {"answers": answers}

    # plan_review / human_review_required
    if review_decision_is_approved(
        resume_value,
        review_card=(interrupt_value if isinstance(interrupt_value, dict) else None),
        allowed_action_ids=_declared_system_approval_actions(interrupt_value),
    ):
        return "plan_review", t("action.plan.approved", lang), {"decision": "approved"}
    if isinstance(resume_value, str) and resume_value.startswith("feedback:"):
        fb = resume_value[len("feedback:"):].strip()
        return "plan_review", t("action.suggest", lang, fb=fb), {"decision": "revise", "feedback": fb}
    return (
        "plan_review",
        t("action.replied", lang, value=resume_value),
        {"decision": "other", "feedback": resume_value},
    )
