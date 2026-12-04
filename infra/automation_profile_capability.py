"""Load and validate Stage 1 automation profiles declared by the workflow skill.

The capability artifact is the source of truth for installed profiles, review-card
copy, required acknowledgements, and deterministic materialization parameters.
Runtime code owns only stable identifiers, feature-gate checks, and content hashes.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Mapping

from infra.config import settings


_REPO_ROOT = Path(__file__).resolve().parents[1]
CAPABILITY_RELATIVE_PATH = (
    "skills/lab-automation-workflow/contracts/stage1_automation_profiles.json"
)
_CAPABILITY_PATH = _REPO_ROOT / CAPABILITY_RELATIVE_PATH
_CAPABILITY_SCHEMA = "lab_automation.stage1_profile_capability.v1"
_SUPPORTED_CONFIRMATION_KIND = "authenticated_automation_profile"
_SUPPORTED_IMPLEMENTATIONS = {"manual_pause_translation.v1"}
_SUPPORTED_FEATURE_FLAGS = {
    "LAB_AUTOMATION_DEVICE_SOP_ENABLED",
    "LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED",
}
_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{2,127}$")


class AutomationProfileCapabilityError(ValueError):
    """The installed profile capability cannot be trusted or applied."""


def _sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _canonical_sha256(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return _sha256_bytes(encoded)


def _required_text(value: Any, *, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise AutomationProfileCapabilityError(
            f"automation profile capability requires {field}"
        )
    return text


def _stable_id(value: Any, *, field: str) -> str:
    text = _required_text(value, field=field)
    if _ID_RE.fullmatch(text) is None:
        raise AutomationProfileCapabilityError(
            f"automation profile capability has invalid {field}"
        )
    return text


def _validate_question(question: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(question, dict):
        raise AutomationProfileCapabilityError(
            f"automation profile capability requires {field}"
        )
    result = copy.deepcopy(question)
    _stable_id(result.get("id"), field=f"{field}.id")
    _required_text(result.get("title"), field=f"{field}.title")
    if result.get("type") != "single_choice":
        raise AutomationProfileCapabilityError(
            f"automation profile capability requires {field}.type=single_choice"
        )
    if result.get("allow_other") is not False or result.get("required") is not True:
        raise AutomationProfileCapabilityError(
            f"automation profile capability requires a closed, required {field}"
        )
    if result.get("default") is not None:
        raise AutomationProfileCapabilityError(
            f"automation profile capability must not default {field}"
        )
    return result


def _validate_profile(profile: Any) -> dict[str, Any]:
    if not isinstance(profile, dict):
        raise AutomationProfileCapabilityError(
            "automation profile capability contains a non-object profile"
        )
    result = copy.deepcopy(profile)
    _stable_id(result.get("id"), field="profiles.id")
    if not isinstance(result.get("enabled"), bool):
        raise AutomationProfileCapabilityError(
            "automation profile capability requires profiles.enabled boolean"
        )
    _required_text(result.get("label"), field="profiles.label")
    _required_text(result.get("description"), field="profiles.description")
    workflow_types = result.get("applicable_workflow_types")
    if not isinstance(workflow_types, list) or not workflow_types or any(
        not isinstance(item, str) or not item.strip() for item in workflow_types
    ):
        raise AutomationProfileCapabilityError(
            "automation profile capability requires applicable_workflow_types"
        )
    implementation_id = _stable_id(
        result.get("implementation_id"), field="profiles.implementation_id"
    )
    if implementation_id not in _SUPPORTED_IMPLEMENTATIONS:
        raise AutomationProfileCapabilityError(
            "automation profile capability names an unsupported implementation"
        )
    confirmation_fields = result.get("confirmation_fields")
    if not isinstance(confirmation_fields, dict) or not confirmation_fields:
        raise AutomationProfileCapabilityError(
            "automation profile capability requires confirmation_fields"
        )
    for field_id, required_value in confirmation_fields.items():
        _stable_id(field_id, field="confirmation_fields.id")
        if required_value is not True:
            raise AutomationProfileCapabilityError(
                "installed profile confirmation fields must require explicit true"
            )
    receipt = result.get("receipt_contract")
    if not isinstance(receipt, dict):
        raise AutomationProfileCapabilityError(
            "automation profile capability requires receipt_contract"
        )
    for key in ("schema_version", "event_schema_version", "scope"):
        _required_text(receipt.get(key), field=f"receipt_contract.{key}")
    materialization = result.get("materialization")
    if not isinstance(materialization, dict):
        raise AutomationProfileCapabilityError(
            "automation profile capability requires materialization"
        )
    for key in ("binding_id", "draft_id", "output_summary"):
        _required_text(materialization.get(key), field=f"materialization.{key}")
    for key in ("resources", "well_inventory", "prompt_directives"):
        if not isinstance(materialization.get(key), list) or not materialization[key]:
            raise AutomationProfileCapabilityError(
                f"automation profile capability requires materialization.{key}"
            )
    return result


def load_automation_profile_capability(
    *, expected_sha256: str | None = None
) -> tuple[dict[str, Any], dict[str, str]]:
    """Return the validated capability and its exact path/SHA identity."""

    try:
        content = _CAPABILITY_PATH.read_bytes()
    except OSError as exc:
        raise AutomationProfileCapabilityError(
            "automation profile capability artifact is unavailable"
        ) from exc
    digest = _sha256_bytes(content)
    if expected_sha256 and digest != str(expected_sha256).strip():
        raise AutomationProfileCapabilityError(
            "automation profile capability changed after the review card was issued"
        )
    try:
        payload = json.loads(content.decode("utf-8"))
    except Exception as exc:
        raise AutomationProfileCapabilityError(
            "automation profile capability artifact is invalid JSON"
        ) from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != _CAPABILITY_SCHEMA:
        raise AutomationProfileCapabilityError(
            "automation profile capability schema is unsupported"
        )
    _stable_id(payload.get("capability_id"), field="capability_id")
    _stable_id(payload.get("source_review_type"), field="source_review_type")
    if payload.get("confirmation_kind") != _SUPPORTED_CONFIRMATION_KIND:
        raise AutomationProfileCapabilityError(
            "automation profile capability confirmation_kind is unsupported"
        )
    flags = payload.get("required_feature_flags")
    if not isinstance(flags, list) or not flags or any(
        flag not in _SUPPORTED_FEATURE_FLAGS for flag in flags
    ):
        raise AutomationProfileCapabilityError(
            "automation profile capability has unsupported feature gates"
        )
    review_card = payload.get("review_card")
    if not isinstance(review_card, dict):
        raise AutomationProfileCapabilityError(
            "automation profile capability requires review_card"
        )
    _required_text(review_card.get("message"), field="review_card.message")
    review_card["selection_question"] = _validate_question(
        review_card.get("selection_question"),
        field="review_card.selection_question",
    )
    unavailable = payload.get("unavailable_review")
    if not isinstance(unavailable, dict):
        raise AutomationProfileCapabilityError(
            "automation profile capability requires unavailable_review"
        )
    _required_text(unavailable.get("message"), field="unavailable_review.message")
    questions = unavailable.get("questions")
    if not isinstance(questions, list) or len(questions) != 1:
        raise AutomationProfileCapabilityError(
            "automation profile capability requires one unavailable review question"
        )
    unavailable_question = _validate_question(
        questions[0], field="unavailable_review.questions[0]"
    )
    options = unavailable_question.get("options")
    if not isinstance(options, list) or not options:
        raise AutomationProfileCapabilityError(
            "automation profile capability unavailable question requires options"
        )
    profiles = payload.get("profiles")
    if not isinstance(profiles, list):
        raise AutomationProfileCapabilityError(
            "automation profile capability requires profiles"
        )
    validated_profiles = [_validate_profile(profile) for profile in profiles]
    profile_ids = [profile["id"] for profile in validated_profiles]
    if len(profile_ids) != len(set(profile_ids)):
        raise AutomationProfileCapabilityError(
            "automation profile capability repeats a profile id"
        )
    payload["profiles"] = validated_profiles
    return payload, {
        "path": CAPABILITY_RELATIVE_PATH,
        "sha256": digest,
    }


def configured_feature_flags(capability: Mapping[str, Any]) -> dict[str, bool]:
    """Resolve only the feature flags admitted by the capability schema."""

    result: dict[str, bool] = {}
    for flag in capability.get("required_feature_flags") or []:
        if flag not in _SUPPORTED_FEATURE_FLAGS:
            raise AutomationProfileCapabilityError(
                "automation profile capability has unsupported feature gates"
            )
        result[flag] = bool(getattr(settings, flag, False))
    return result


def capability_gates_open(capability: Mapping[str, Any]) -> bool:
    return all(configured_feature_flags(capability).values())


def profile_definition_sha256(profile: Mapping[str, Any]) -> str:
    return _canonical_sha256(profile)


def available_profiles(capability: Mapping[str, Any]) -> list[dict[str, Any]]:
    if not capability_gates_open(capability):
        return []
    return [
        copy.deepcopy(profile)
        for profile in capability.get("profiles") or []
        if isinstance(profile, dict) and profile.get("enabled") is True
    ]


def build_stage1_profile_confirmation_card(
    review_input: Any,
) -> dict[str, Any] | None:
    """Build the Stage 1 transition card entirely from the skill artifact."""

    if not isinstance(review_input, dict):
        return None
    try:
        capability, reference = load_automation_profile_capability()
    except AutomationProfileCapabilityError:
        return None
    if str(review_input.get("review_type") or "").strip() != str(
        capability["source_review_type"]
    ):
        return None
    if not capability_gates_open(capability):
        return None
    profiles = available_profiles(capability)
    if not profiles:
        result = copy.deepcopy(capability["unavailable_review"])
        result["capability_status"] = "unavailable"
        result["capability_code"] = "no_enabled_automation_profile"
        result["capability_contract_ref"] = reference
        return result
    question = copy.deepcopy(capability["review_card"]["selection_question"])
    question["options"] = [
        {
            "value": profile["id"],
            "label": profile["label"],
            "description": profile["description"],
        }
        for profile in profiles
    ]
    return {
        "message": capability["review_card"]["message"],
        "confirmation_kind": capability["confirmation_kind"],
        "capability_status": "available",
        "capability_contract_ref": reference,
        "profile_question_id": question["id"],
        "questions": [question],
    }


def resolve_automation_profile(
    profile_id: str,
    *,
    expected_capability_sha256: str | None = None,
    require_available: bool = True,
) -> tuple[dict[str, Any], dict[str, str]]:
    capability, reference = load_automation_profile_capability(
        expected_sha256=expected_capability_sha256
    )
    matches = [
        profile
        for profile in capability["profiles"]
        if profile["id"] == str(profile_id or "").strip()
    ]
    if len(matches) != 1:
        raise AutomationProfileCapabilityError(
            "selected automation profile is not installed"
        )
    profile = copy.deepcopy(matches[0])
    if profile.get("enabled") is not True:
        raise AutomationProfileCapabilityError(
            "selected automation profile is disabled"
        )
    if require_available and not capability_gates_open(capability):
        raise AutomationProfileCapabilityError(
            "selected automation profile capability gates are closed"
        )
    profile["profile_definition_sha256"] = profile_definition_sha256(profile)
    return profile, reference


def validate_confirmation_fields(
    profile: Mapping[str, Any], submitted: Mapping[str, Any]
) -> dict[str, bool]:
    expected = dict(profile.get("confirmation_fields") or {})
    actual = dict(submitted or {})
    if actual != expected:
        raise AutomationProfileCapabilityError(
            "automation profile confirmation fields do not match the installed profile"
        )
    return {str(key): bool(value) for key, value in expected.items()}


def validate_confirmation_receipt(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a receipt against the current skill capability identity."""

    profile_id = str(payload.get("profile_id") or "").strip()
    expected_capability_sha256 = str(
        payload.get("profile_capability_sha256") or ""
    ).strip()
    if not expected_capability_sha256:
        raise AutomationProfileCapabilityError(
            "automation confirmation receipt lacks the profile capability hash"
        )
    profile, reference = resolve_automation_profile(
        profile_id,
        expected_capability_sha256=expected_capability_sha256,
        require_available=False,
    )
    receipt_contract = profile["receipt_contract"]
    required = {
        "schema_version": receipt_contract["schema_version"],
        "profile_id": profile_id,
        "profile_capability_path": reference["path"],
        "profile_capability_sha256": reference["sha256"],
        "profile_definition_sha256": profile["profile_definition_sha256"],
        "scope": receipt_contract["scope"],
        "confirmation_fields": profile["confirmation_fields"],
    }
    if any(payload.get(key) != value for key, value in required.items()):
        raise AutomationProfileCapabilityError(
            "automation confirmation receipt does not match its installed profile"
        )
    for key, value in profile["confirmation_fields"].items():
        if payload.get(key) != value:
            raise AutomationProfileCapabilityError(
                "automation confirmation receipt acknowledgement mismatch"
            )
    if not isinstance(payload.get("artifacts"), dict):
        raise AutomationProfileCapabilityError(
            "automation confirmation receipt lacks artifact bindings"
        )
    return dict(payload)


__all__ = [
    "AutomationProfileCapabilityError",
    "CAPABILITY_RELATIVE_PATH",
    "available_profiles",
    "build_stage1_profile_confirmation_card",
    "capability_gates_open",
    "configured_feature_flags",
    "load_automation_profile_capability",
    "profile_definition_sha256",
    "resolve_automation_profile",
    "validate_confirmation_fields",
    "validate_confirmation_receipt",
]
