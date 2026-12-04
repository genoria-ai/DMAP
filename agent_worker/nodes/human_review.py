"""Handle plan, clarification, and contextual-safety review interrupts."""

import copy
import json
import math
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from loguru import logger
from langgraph.types import interrupt
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from contracts.state import AgentState
from agent_worker.guards.cancel import raise_if_run_cancelled
from agent_worker.biosafety import (
    build_interrupt_payload as build_biosafety_interrupt_payload,
    mark_confirmed as mark_biosafety_confirmed,
    requires_confirmation as biosafety_requires_confirmation,
)
from agent_worker.contextual_biosafety import assess_contextual_biosafety
from agent_worker.review_decision import (
    review_decision_action_id,
    review_decision_is_approved,
)
from infra.automation_profile_capability import (
    load_automation_profile_capability,
    resolve_automation_profile,
    validate_confirmation_fields,
)


_SYSTEM_REVIEW_CONTRACT_SCHEMA = "system_review_action_contract.v1"
_PLAN_APPROVAL_ACTIONS = frozenset({"approved"})
_BIOSAFETY_APPROVAL_ACTIONS = frozenset({"approved"})
_CLARIFICATION_SKIP_EFFECTS = frozenset({"skip", "use_defaults"})


def _system_review_payload(
    payload: Mapping[str, Any],
    *,
    contract_id: str,
) -> dict[str, Any]:
    """Bind a small system-owned review card to exact action semantics."""

    result = copy.deepcopy(dict(payload))
    options = result.get("options")
    if not isinstance(options, list):
        options = []
    normalized_options: list[dict[str, Any]] = []
    for raw_option in options:
        if not isinstance(raw_option, Mapping):
            continue
        option = copy.deepcopy(dict(raw_option))
        action_id = str(option.get("id") or "").strip()
        if action_id == "approved":
            option["effect"] = "approve"
        elif action_id:
            option["effect"] = "reject"
        normalized_options.append(option)
    result["options"] = normalized_options
    result["decision_contract"] = {
        "schema_version": _SYSTEM_REVIEW_CONTRACT_SCHEMA,
        "contract_id": contract_id,
        "approval_action_ids": ["approved"],
    }
    return result


def _parse_response_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    return dict(parsed) if isinstance(parsed, Mapping) else None


def _answer_is_present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict)):
        return bool(value)
    return True


def _question_option_values(question: Mapping[str, Any]) -> set[str]:
    values: set[str] = set()
    options = question.get("options")
    if not isinstance(options, list):
        return values
    for option in options:
        if isinstance(option, Mapping):
            value = option.get("value")
            if value in (None, ""):
                value = option.get("id")
        else:
            value = option
        if isinstance(value, str) and value.strip():
            values.add(value.strip())
    return values


def _validate_question_answer(
    question: Mapping[str, Any],
    answer: Any,
) -> str | None:
    """Validate one submitted answer against the question that was shown."""

    question_type = str(question.get("type") or "single_choice").strip()
    allow_other = question.get("allow_other") is True
    option_values = _question_option_values(question)

    if question_type == "single_choice":
        if not isinstance(answer, str) or not answer.strip():
            return "requires one non-empty choice"
        if option_values and answer not in option_values and not allow_other:
            return "is not one of the choices on the current card"
        if not option_values and not allow_other:
            return "cannot be answered because the current card has no choices"
        return None
    if question_type == "multi_choice":
        if not isinstance(answer, list) or not answer:
            return "requires one or more choices"
        if any(not isinstance(item, str) or not item.strip() for item in answer):
            return "contains an invalid choice"
        if option_values and not allow_other and any(
            item not in option_values for item in answer
        ):
            return "contains a choice that was not offered on the current card"
        if not option_values and not allow_other:
            return "cannot be answered because the current card has no choices"
        return None
    if question_type == "free_text":
        if not isinstance(answer, str) or not answer.strip():
            return "requires non-empty text"
        return None
    if question_type == "number":
        if (
            isinstance(answer, bool)
            or not isinstance(answer, (int, float))
            or not math.isfinite(float(answer))
        ):
            return "requires a number"
        return None
    return "uses an unsupported question type"


def _declared_clarification_action(
    clarification: Mapping[str, Any],
    action_id: str | None,
) -> dict[str, Any] | None:
    if not action_id:
        return None
    actions = clarification.get("actions")
    if not isinstance(actions, list):
        return None
    matches = [
        dict(action)
        for action in actions
        if isinstance(action, Mapping)
        and str(action.get("id") or "").strip() == action_id
    ]
    return matches[0] if len(matches) == 1 else None


def _validated_clarification_response(
    clarification: Mapping[str, Any],
    response: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate a fresh clarification resume against its exact question set."""

    questions = clarification.get("questions")
    if not isinstance(questions, list) or not questions:
        return None, "The current clarification has no valid questions."
    if any(not isinstance(question, Mapping) for question in questions):
        return None, "The current clarification contains a malformed question."
    question_ids = [
        str(question.get("id") or "").strip()
        for question in questions
        if isinstance(question, Mapping)
    ]
    if any(not question_id for question_id in question_ids) or len(
        set(question_ids)
    ) != len(question_ids):
        return None, "The current clarification has invalid question identities."

    payload = _parse_response_object(response)
    action_id = review_decision_action_id(response)
    declared_action = _declared_clarification_action(clarification, action_id)
    if payload is None:
        if declared_action is None:
            return None, "Submit structured answers for the current questions."
        effect = str(declared_action.get("effect") or "").strip()
        if effect not in _CLARIFICATION_SKIP_EFFECTS:
            return None, "The selected action cannot resolve this clarification."
        payload = {"action": action_id}

    action_fields = {
        key for key in ("action", "id", "decision", "status") if key in payload
    }
    if action_fields and action_id is None:
        return None, "The response contains an ambiguous action."
    if action_id is not None and declared_action is None:
        return None, "The selected action was not declared by this card."
    allowed_fields = {"answers", *action_fields}
    if any(key not in allowed_fields for key in payload):
        return None, "The response contains fields not declared by this card."

    if action_id is not None and "answers" not in payload:
        assert declared_action is not None
        effect = str(declared_action.get("effect") or "").strip()
        if effect == "use_defaults":
            answers = {
                question_id: question.get("default")
                for question_id, question in zip(question_ids, questions)
                if question.get("default") not in (None, "")
            }
            payload = {"action": action_id, "answers": answers}
        elif effect == "skip":
            return {"action": action_id, "answers": {}, "skipped": True}, None
        else:
            return None, "The selected action cannot resolve this clarification."

    answers = payload.get("answers")
    if not isinstance(answers, Mapping):
        return None, "Submit answers as a structured answers object."
    unknown = sorted(str(key) for key in answers if str(key) not in question_ids)
    if unknown:
        return None, "The response contains answers for unknown questions."

    canonical_answers: dict[str, Any] = {}
    for question_id, question in zip(question_ids, questions):
        answer = answers.get(question_id)
        if not _answer_is_present(answer):
            if question.get("required", True) is True:
                return None, f"A required answer is missing for {question_id}."
            continue
        error = _validate_question_answer(question, answer)
        if error:
            return None, f"The answer for {question_id} {error}."
        canonical_answers[question_id] = answer

    canonical: dict[str, Any] = {"answers": canonical_answers}
    if action_id and declared_action is not None:
        canonical["action"] = action_id
    return canonical, None


def _clarification_interrupt_until_valid(
    interrupt_payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Re-present the exact clarification until a typed response is supplied."""

    card = copy.deepcopy(dict(interrupt_payload))
    while True:
        response = interrupt(card)
        clarification = card.get("clarification")
        clarification = (
            clarification if isinstance(clarification, Mapping) else {}
        )
        validated, error = _validated_clarification_response(
            clarification,
            response,
        )
        if validated is not None:
            return validated
        retry = copy.deepcopy(card)
        retry_clarification = retry.get("clarification")
        retry_clarification = (
            dict(retry_clarification)
            if isinstance(retry_clarification, Mapping)
            else {}
        )
        retry_clarification["validation_error"] = {
            "code": "invalid_clarification_response",
            "message": error
            or "Submit a structured response for the current clarification.",
        }
        retry["clarification"] = retry_clarification
        retry["description"] = error or (
            "Submit a structured response for the current clarification."
        )
        card = retry


def _selected_automation_profile(
    review_action: Any,
    *,
    question_id: str | None = None,
) -> str | None:
    """Read a profile choice by the stable question id declared by the skill."""

    payload = review_action
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None
    if not isinstance(payload, dict):
        return None
    answers = payload.get("answers")
    if not isinstance(answers, dict):
        return None
    if not question_id:
        try:
            capability, _reference = load_automation_profile_capability()
            question_id = str(
                capability["review_card"]["selection_question"]["id"]
            )
        except Exception:
            return None
    value = answers.get(question_id)
    return str(value).strip() if isinstance(value, str) and value.strip() else None


async def _materialize_automation_profile_confirmation(
    *,
    clarification: dict[str, Any],
    review_action: Any,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Persist authenticated strict inputs from an explicit profile choice."""

    contract_ref = clarification.get("capability_contract_ref")
    if not isinstance(contract_ref, dict):
        raise ValueError("the automation profile capability identity is missing")
    expected_sha256 = str(contract_ref.get("sha256") or "").strip()
    capability, current_ref = load_automation_profile_capability(
        expected_sha256=expected_sha256
    )
    if contract_ref != current_ref:
        raise ValueError("the automation profile capability identity is invalid")
    question_id = str(clarification.get("profile_question_id") or "").strip()
    declared_question_id = str(
        capability["review_card"]["selection_question"]["id"]
    )
    if question_id != declared_question_id:
        raise ValueError("the automation profile question identity is invalid")
    selected = _selected_automation_profile(
        review_action,
        question_id=question_id,
    )
    if not selected:
        raise ValueError("an installed automation profile was not selected")
    profile, _profile_ref = resolve_automation_profile(
        selected,
        expected_capability_sha256=expected_sha256,
    )
    confirmation_fields = validate_confirmation_fields(
        profile,
        profile["confirmation_fields"],
    )
    configurable = config.get("configurable", {})
    session_id = str(
        configurable.get("session_id") or configurable.get("thread_id") or ""
    ).strip()
    user_id = str(configurable.get("user_id") or "").strip()
    if not session_id or not user_id:
        raise ValueError("authenticated session identity is unavailable")

    from infra.automation_confirmation import confirm_automation_profile
    from infra.database import async_session

    async with async_session() as db:
        return await confirm_automation_profile(
            db,
            session_id=UUID(session_id),
            user_id=UUID(user_id),
            profile_id=selected,
            profile_capability_sha256=expected_sha256,
            confirmation_fields=confirmation_fields,
        )


def _render_review_action(review_action: Any) -> str:
    if isinstance(review_action, str):
        return review_action
    try:
        return json.dumps(review_action, ensure_ascii=False, default=str)
    except Exception:
        return str(review_action)


def _clarification_semantic_resolutions(
    clarification: Mapping[str, Any],
    review_action: Any,
) -> list[dict[str, Any]]:
    """Preserve typed workflow semantics after the display card is cleared."""

    payload = _parse_response_object(review_action)
    answers = payload.get("answers") if isinstance(payload, Mapping) else None
    questions = clarification.get("questions")
    if not isinstance(answers, Mapping) or not isinstance(questions, list):
        return []
    resolutions: list[dict[str, Any]] = []
    for question in questions:
        if not isinstance(question, Mapping):
            continue
        question_id = str(question.get("id") or "").strip()
        semantic_key = str(question.get("semantic_context_key") or "").strip()
        if not question_id or question_id not in answers:
            continue
        if not semantic_key:
            # A route-conflict card intentionally omits
            # ``semantic_context_key`` because one user choice resolves two
            # independent manifest dimensions (endpoint and assembly mode).
            # Derive that pair from the installed route contract rather than
            # relying on a target-specific question id.  Without this bridge
            # the Planner has only the rendered option text after resume and
            # may author ``clarification:<question_id>`` sources that the
            # provenance validator correctly rejects as unauthenticated.
            route = _assembly_route_choice_semantics(
                question,
                answers[question_id],
            )
            if route is not None:
                workflow_scope, assembly_mode = route
                resolutions.extend(
                    [
                        {
                            "question_id": question_id,
                            "semantic_context_key": "workflow_scope",
                            "value": workflow_scope,
                        },
                        {
                            "question_id": question_id,
                            "semantic_context_key": "assembly_mode",
                            "value": assembly_mode,
                        },
                    ]
                )
            continue
        resolutions.append(
            {
                "question_id": question_id,
                "semantic_context_key": semantic_key,
                "value": copy.deepcopy(answers[question_id]),
            }
        )
    return resolutions


def _assembly_route_choice_semantics(
    question: Mapping[str, Any],
    answer: Any,
) -> tuple[str, str] | None:
    """Resolve an explicit route-conflict option against the installed routes.

    The route question is deliberately an unbound, ordinary clarification: one
    option may choose both ``workflow_scope`` and ``assembly_mode``.  Its option
    values are authored by the Planner, so this helper never trusts a fixed
    target-specific menu.  It loads the manifest's allowed route pairs and only
    accepts a pair whose scope and mode are both present in the selected option
    value/label/description.  Ambiguous or opaque values remain unresolved and
    therefore fail closed in the normal Planner contract checks.
    """

    if isinstance(answer, (list, tuple, dict)):
        return None
    selected = str(answer or "").strip()
    if not selected:
        return None

    try:
        from agent_worker.gene_assembly_phase_contract import (
            gene_assembly_planner_contract_context,
        )

        binding = gene_assembly_planner_contract_context().get("planner_binding")
    except Exception:
        logger.exception(
            "[clarification] Unable to load gene-assembly route contract"
        )
        return None

    route_pairs: set[tuple[str, str]] = set()
    choice_pairs: dict[str, tuple[str, str]] = {}
    for requirement in (binding or {}).get("route_requirements") or []:
        if not isinstance(requirement, Mapping):
            continue
        when = requirement.get("when")
        if not isinstance(when, Mapping):
            continue
        scope = str(when.get("workflow_scope") or "").strip()
        mode = str(when.get("assembly_mode") or "").strip()
        if scope and mode:
            route_pairs.add((scope, mode))
            for raw_choice in requirement.get("choice_values") or []:
                choice = str(raw_choice or "").strip()
                if not choice:
                    continue
                normalized_choice = (
                    choice.casefold()
                    .replace("-", "_")
                    .replace("/", "_")
                    .replace(":", "_")
                )
                prior = choice_pairs.get(normalized_choice)
                if prior is not None and prior != (scope, mode):
                    # A duplicated alias is unsafe; leave it unresolved so
                    # the planner fails closed instead of guessing.
                    choice_pairs[normalized_choice] = ("", "")
                else:
                    choice_pairs[normalized_choice] = (scope, mode)
    if not route_pairs:
        return None

    normalized_selected = (
        selected.casefold()
        .replace("-", "_")
        .replace("/", "_")
        .replace(":", "_")
    )
    explicit_selected_pair = choice_pairs.get(normalized_selected)
    if explicit_selected_pair and all(explicit_selected_pair):
        return explicit_selected_pair

    option_text = selected
    for option in question.get("options") or []:
        if not isinstance(option, Mapping):
            continue
        value = str(option.get("value") or option.get("id") or "").strip()
        if value == selected:
            option_text = " ".join(
                part
                for part in (
                    value,
                    str(option.get("label") or ""),
                    str(option.get("description") or ""),
                )
                if part.strip()
            )
            break

    normalized_selected = (
        selected.casefold()
        .replace("-", "_")
        .replace("/", "_")
        .replace(":", "_")
    )
    normalized = (
        option_text.casefold()
        .replace("-", "_")
        .replace("/", "_")
        .replace(":", "_")
    )

    explicit_pair = choice_pairs.get(normalized_selected) or choice_pairs.get(normalized)
    if explicit_pair and all(explicit_pair):
        return explicit_pair

    def dimension_present(value: str) -> bool:
        token = value.casefold().replace("-", "_")
        if token in normalized:
            return True
        aliases = {
            "full_alphatool": ("full", "alphatool"),
            "assembly_only": ("assembly", "only"),
            "vector_frame_only": ("vector", "frame", "only"),
            "vector_cloning": ("vector", "clon"),
            "gene_only_pca": ("gene", "only", "pca"),
        }
        return all(part in normalized for part in aliases.get(token, ()))

    matches = [
        pair
        for pair in sorted(route_pairs)
        if dimension_present(pair[0]) and dimension_present(pair[1])
    ]
    return matches[0] if len(matches) == 1 else None


def _merge_clarification_resolutions(
    existing: Any,
    current: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep the latest answer for each protected semantic dimension."""

    merged: dict[str, dict[str, Any]] = {}
    for raw in [*(existing if isinstance(existing, list) else []), *current]:
        if not isinstance(raw, Mapping):
            continue
        semantic_key = str(raw.get("semantic_context_key") or "").strip()
        question_id = str(raw.get("question_id") or "").strip()
        if not semantic_key or not question_id or "value" not in raw:
            continue
        merged[semantic_key] = {
            "question_id": question_id,
            "semantic_context_key": semantic_key,
            "value": copy.deepcopy(raw["value"]),
        }
    return list(merged.values())


def _safety_clarification_payload(state: AgentState) -> dict[str, Any] | None:
    """Turn a semantic `clarify` verdict into the standard free-text UI flow."""

    biosafety = dict(state.get("biosafety") or {})
    if (
        biosafety.get("assessment_method") != "contextual_llm"
        or biosafety.get("safety_decision") != "clarify"
    ):
        return None
    question = str(biosafety.get("clarification_question") or "").strip()
    if not question:
        return None
    return {
        "type": "clarification",
        "interrupt_type": "clarification",
        "description": (
            "One risk-relevant fact is needed before the contextual safety "
            "assessment can be completed."
        ),
        "clarification": {
            "message": "Please provide the missing safety context.",
            "questions": [
                {
                    "id": "biosafety_risk_context",
                    "title": question,
                    "subtitle": (
                        "Answer the specific question above; ordinary design choices "
                        "do not require a safety declaration."
                    ),
                    "type": "free_text",
                    "options": [],
                    "allow_other": True,
                    "required": True,
                    "default": None,
                }
            ],
        },
        "biosafety": biosafety,
    }


async def _reassess_after_user_feedback(
    state: AgentState,
    *,
    review_action: Any,
    feedback_message: HumanMessage,
    config: RunnableConfig,
):
    """Reassess when an interrupt response changes the operative task context."""

    existing = dict(state.get("biosafety") or {})
    if existing.get("assessment_method") not in {
        "contextual_llm",
        "contextual_model_unavailable",
    }:
        return None
    return await assess_contextual_biosafety(
        current_request=_render_review_action(review_action),
        conversation=[*(state.get("messages") or []), feedback_message],
        session_work_context={
            "assessment_scope": "user_feedback_resume",
            "current_stage": "human_review_resume",
            "workflow_name": state.get("workflow_name"),
            "active_phase": state.get("active_phase"),
            "phase_plan": state.get("phase_plan") or [],
            "todo_state": state.get("todos") or [],
            "current_todo": state.get("current_todo"),
            "clarification_pending": state.get("clarification"),
            "artifact_evidence": state.get("artifact_context") or {},
            "routing_mode": state.get("routing_mode"),
            "plan_action_hint": state.get("routing_plan_action"),
        },
        existing_state=existing,
        config=config,
    )


def _just_answered_clarification(state: AgentState) -> bool:
    """Return whether planning resumed immediately after clarification.

    When the latest `HumanMessage` starts with ``User Feedback:``, the
    clarification answer has already re-entered the planning flow. Emitting
    another plan-review interrupt would create a duplicate UI boundary.
    """
    messages = state.get("messages", [])
    for msg in reversed(messages[-10:]):
        if isinstance(msg, HumanMessage):
            content = msg.content if isinstance(msg.content, str) else ""
            if content.startswith("User Feedback:"):
                return True
            if content and not content.startswith("User Feedback:"):
                return False
    return False


async def wait_for_review_node(state: AgentState, config: RunnableConfig):
    """Pause execution until the user answers a review or clarification prompt.

    Returns:
        dict: State updates to apply after the `Run` resumes.
    """
    await raise_if_run_cancelled(config)
    logger.info("[wait_for_review_node] >>> ENTER - About to call interrupt()")

    clarification = state.get("clarification")
    safety_clarification = _safety_clarification_payload(state)
    has_todos = bool(state.get("todos") or [])
    interrupt_kind: str
    system_review_card: dict[str, Any] | None = None

    if clarification and clarification.get("questions"):
        interrupt_kind = "clarification"
        logger.info(
            f"[wait_for_review_node] Clarification mode: "
            f"{len(clarification['questions'])} questions"
        )
        review_action = _clarification_interrupt_until_valid(
            {
                "type": "clarification",
                "interrupt_type": "clarification",
                "description": clarification.get(
                    "message", "Please answer the following questions."
                ),
                "clarification": clarification,
            }
        )
    elif safety_clarification is not None:
        interrupt_kind = "biosafety_clarification"
        logger.info("[wait_for_review_node] Contextual safety clarification mode")
        review_action = _clarification_interrupt_until_valid(safety_clarification)
    elif biosafety_requires_confirmation(state.get("biosafety")):
        interrupt_kind = "biosafety_confirmation"
        logger.info("[wait_for_review_node] Biosafety confirmation mode")
        system_review_card = _system_review_payload(
            build_biosafety_interrupt_payload(
                state.get("biosafety"),
                lang=str(state.get("response_language") or "en"),
            ),
            contract_id="contextual-biosafety-confirmation.v1",
        )
        review_action = interrupt(system_review_card)
    elif not has_todos:
        logger.warning(
            "[wait_for_review_node] Review requested without clarification "
            "or todos; sending planner back to regenerate"
        )
        return {
            "messages": [
                HumanMessage(
                    content=(
                        "User Feedback: Planner produced neither a clarification "
                        "request nor an executable plan. Regenerate a valid "
                        "clarification or plan before asking for review."
                    )
                )
            ]
        }
    else:
        interrupt_kind = "plan_review"
        system_review_card = _system_review_payload(
            {
                "type": "human_review_required",
                "interrupt_type": "human_review_required",
                "description": "Plan proposed. Waiting for user review.",
                "options": [
                    {
                        "id": "approved",
                        "label": "Approve and run",
                        "variant": "primary",
                    },
                    {
                        "id": "feedback",
                        "label": "Request changes",
                        "variant": "secondary",
                    },
                ],
            },
            contract_id="plan-review.v1",
        )
        review_action = interrupt(system_review_card)

    logger.info(f"[wait_for_review_node] Resumed with action: {review_action}")
    await raise_if_run_cancelled(config)

    result: dict = {}

    # Clear the consumed clarification payload so a later checkpoint cannot
    # reopen the old question set.
    if interrupt_kind == "clarification":
        result["clarification"] = None
        semantic_resolutions = _clarification_semantic_resolutions(
            clarification if isinstance(clarification, Mapping) else {},
            review_action,
        )
        if semantic_resolutions:
            result["clarification_resolutions"] = _merge_clarification_resolutions(
                state.get("clarification_resolutions"),
                semantic_resolutions,
            )

    if (
        interrupt_kind == "clarification"
        and isinstance(clarification, dict)
        and clarification.get("confirmation_kind")
        == "authenticated_automation_profile"
    ):
        try:
            confirmation = await _materialize_automation_profile_confirmation(
                clarification=clarification,
                review_action=review_action,
                config=config,
            )
        except Exception as exc:
            logger.exception(
                "[wait_for_review_node] Failed to persist AlphaTool profile confirmation"
            )
            retry = dict(clarification)
            retry["message"] = (
                "The offline AlphaTool profile could not be bound to the current "
                f"reviewed artifacts: {exc}. Please retry after the Stage 1 "
                "review artifacts are available."
            )
            return {
                "clarification": retry,
                "messages": [
                    HumanMessage(
                        content=(
                            "User Feedback: AlphaTool offline profile confirmation "
                            "was not persisted; downstream automation remains blocked."
                        )
                    )
                ],
            }
        logger.info(
            "[wait_for_review_node] Persisted offline AlphaTool confirmation "
            f"run={confirmation.get('confirmation_run_id')}"
        )

    # Dispatch by the exact branch emitted before interrupt(). A state may
    # legitimately contain both a pending clarification and a conservative
    # biosafety assessment; re-reading global biosafety here used to consume a
    # target-choice JSON answer as a biosafety rejection.
    if interrupt_kind == "biosafety_confirmation":
        if review_decision_is_approved(
            review_action,
            review_card=system_review_card,
            allowed_action_ids=_BIOSAFETY_APPROVAL_ACTIONS,
        ):
            result["biosafety"] = mark_biosafety_confirmed(
                state.get("biosafety"),
                confirmed=True,
                reason="user confirmed biosafety boundary",
            )
            result["messages"] = [
                HumanMessage(
                    content=(
                        "User Feedback: Biosafety confirmed. Continue planning "
                        "within the confirmed legal authorization and institutional "
                        "safety boundary."
                    )
                )
            ]
        else:
            result["biosafety"] = mark_biosafety_confirmed(
                state.get("biosafety"),
                confirmed=False,
                reason=f"biosafety confirmation not approved: {review_action}",
            )
            result["messages"] = [
                HumanMessage(
                    content=(
                        "User Feedback: Biosafety confirmation was not approved. "
                        f"Stop execution-type work. Response: {review_action}"
                    )
                )
            ]
    elif interrupt_kind in {"clarification", "biosafety_clarification"}:
        # A clarification always returns typed answers (or an explicitly
        # declared skip/default action) to the planner so its plan can be
        # rebuilt from the exact user response.
        planner_feedback = review_action
        if interrupt_kind == "clarification" and result.get(
            "clarification_resolutions"
        ):
            planner_feedback = {
                **(
                    dict(review_action)
                    if isinstance(review_action, Mapping)
                    else {"response": review_action}
                ),
                "semantic_resolutions": result["clarification_resolutions"],
            }
        rendered = _render_review_action(planner_feedback)
        feedback_message = HumanMessage(content=f"User Feedback: {rendered}")
        result["messages"] = [feedback_message]
        reassessed = await _reassess_after_user_feedback(
            state,
            review_action=review_action,
            feedback_message=feedback_message,
            config=config,
        )
        if reassessed is not None:
            result["biosafety"] = reassessed
    elif not review_decision_is_approved(
        review_action,
        review_card=system_review_card,
        allowed_action_ids=_PLAN_APPROVAL_ACTIONS,
    ):
        feedback_message = HumanMessage(content=f"User Feedback: {review_action}")
        result["messages"] = [feedback_message]
        reassessed = await _reassess_after_user_feedback(
            state,
            review_action=review_action,
            feedback_message=feedback_message,
            config=config,
        )
        if reassessed is not None:
            result["biosafety"] = reassessed
    else:
        result["messages"] = [HumanMessage(content="Plan approved.")]

    return result
