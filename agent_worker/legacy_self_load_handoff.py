"""Read-only recovery for checkpoints created by the removed self-load Todo.

Fresh plans must never import this module to author work.  It exists only so a
checkpoint that already contains the former standalone guidance Todo can be
validated against the exact approved terminal bundle and closed without any
device or network action.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from agent_worker.alphatool_handoff import (
    ApprovedAlphaToolBuild,
    latest_approved_alphatool_build,
    load_automation_terminal_endpoint,
)
from agent_worker.workspace_artifacts import load_automation_workflow_manifest


_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _legacy_contract() -> dict[str, Any] | None:
    manifest = load_automation_workflow_manifest()
    compatibility = (
        manifest.get("legacy_compatibility")
        if isinstance(manifest, Mapping)
        else None
    )
    raw = (
        compatibility.get("obsolete_post_terminal_todo")
        if isinstance(compatibility, Mapping)
        else None
    )
    if not isinstance(raw, Mapping):
        return None
    record_equals = raw.get("record_context_equals")
    strict_equals = raw.get("strict_context_equals")
    prefix = str(raw.get("strict_id_prefix") or "")
    forbidden = raw.get("forbidden_phase_fields")
    if (
        raw.get("ignore_only_after_terminal_approval") is not True
        or not isinstance(record_equals, Mapping)
        or not record_equals
        or not isinstance(strict_equals, Mapping)
        or not strict_equals
        or not prefix
        or not isinstance(forbidden, list)
        or not forbidden
        or not all(isinstance(value, str) and value.strip() for value in forbidden)
    ):
        return None
    return {
        "record_context_equals": dict(record_equals),
        "strict_context_equals": dict(strict_equals),
        "strict_id_prefix": prefix,
        "forbidden_phase_fields": tuple(value.strip() for value in forbidden),
    }


def _context(todo: Mapping[str, Any]) -> Mapping[str, Any]:
    value = todo.get("context")
    return value if isinstance(value, Mapping) else {}


def _value(todo: Mapping[str, Any], key: str) -> Any:
    value = todo.get(key)
    if value not in (None, ""):
        return value
    return _context(todo).get(key)


def _safe_path(value: Any) -> str:
    path = str(value or "").strip().replace("\\", "/")
    if not path or "\x00" in path or ".." in path.split("/"):
        return ""
    return path


def _artifact_ref(
    value: Any,
    *,
    expected_instance: str,
    required_role: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    path = _safe_path(
        value.get("path") or value.get("artifact_path") or value.get("file_path")
    )
    sha256 = str(
        value.get("sha256") or value.get("artifact_sha256") or ""
    ).strip().lower()
    role = str(value.get("role") or "").strip().lower()
    producer = str(
        value.get("producer_workflow_instance_id")
        or value.get("workflow_instance_id")
        or ""
    ).strip()
    if (
        not path
        or not _SHA256_RE.fullmatch(sha256)
        or not role
        or producer != expected_instance
        or (required_role is not None and role != required_role)
    ):
        return None
    ref: dict[str, Any] = {
        "path": path,
        "sha256": sha256,
        "role": role,
        "producer_workflow_instance_id": producer,
    }
    size_bytes = value.get("size_bytes")
    if isinstance(size_bytes, int) and size_bytes >= 0:
        ref["size_bytes"] = size_bytes
    return ref


def is_obsolete_self_load_handoff_record(todo: Mapping[str, Any]) -> bool:
    """Recognize old metadata so it cannot become a required fifth phase."""

    contract = _legacy_contract()
    if contract is None:
        return False
    context = _context(todo)
    return all(
        context.get(key) == expected
        for key, expected in contract["record_context_equals"].items()
    )


def is_legacy_self_load_handoff_todo(todo: Mapping[str, Any]) -> bool:
    """Recognize the strict standalone shape emitted by the last legacy producer."""

    contract = _legacy_contract()
    if contract is None:
        return False
    context = _context(todo)
    return str(todo.get("id") or "").startswith(
        contract["strict_id_prefix"]
    ) and all(
        context.get(key) == expected
        for key, expected in contract["strict_context_equals"].items()
    )


def validate_legacy_self_load_handoff_binding(
    state: Mapping[str, Any],
    handoff_todo: Mapping[str, Any],
) -> tuple[ApprovedAlphaToolBuild | None, str | None]:
    """Validate one old checkpoint against its approved terminal bytes."""

    if not is_legacy_self_load_handoff_todo(handoff_todo):
        return None, "The legacy Todo is not strict standalone read-only guidance."
    legacy_contract = _legacy_contract()
    endpoint = load_automation_terminal_endpoint()
    if legacy_contract is None or endpoint is None:
        return None, "The Skill-owned legacy compatibility contract is unavailable."
    context = _context(handoff_todo)
    source_todo_id = str(context.get("source_target_todo_id") or "").strip()
    source_instance = str(
        context.get("source_workflow_instance_id") or ""
    ).strip()
    if not source_todo_id or not source_instance:
        return None, "The legacy guidance is not bound to one terminal workflow instance."

    forbidden_phase_fields = legacy_contract["forbidden_phase_fields"]
    if any(
        handoff_todo.get(key) not in (None, "")
        or context.get(key) not in (None, "")
        for key in forbidden_phase_fields
    ):
        return None, "Legacy standalone guidance must not carry workflow-phase metadata."

    build = latest_approved_alphatool_build(
        state,
        source_todo_id=source_todo_id,
        workflow_instance_id=source_instance,
        allow_legacy_review_decision=True,
    )
    if build is None:
        return None, "No matching approved AlphaTool terminal build was found."

    copied_review_id = str(context.get("source_review_tool_call_id") or "").strip()
    if copied_review_id != build.review_tool_call_id:
        return None, "The legacy review identity does not match the approved build."

    copied_bundle = _artifact_ref(
        context.get("offline_bundle_artifact"),
        expected_instance=source_instance,
        required_role=endpoint.required_artifact_role,
    )
    if copied_bundle is None:
        return None, "The legacy guidance lacks an exact offline-bundle reference."
    for key in ("path", "sha256", "role", "producer_workflow_instance_id"):
        if copied_bundle.get(key) != build.offline_bundle_artifact.get(key):
            return None, "The legacy bundle identity does not match the approved build."
    expected_size = build.offline_bundle_artifact.get("size_bytes")
    if expected_size is not None and copied_bundle.get("size_bytes") != expected_size:
        return None, "The legacy bundle size does not match the approved build."
    if _safe_path(_value(handoff_todo, "entry_artifact")) != copied_bundle["path"]:
        return None, "The legacy entry artifact does not match the approved bundle."

    copied_artifacts = context.get("handoff_artifacts")
    copied_artifacts = copied_artifacts if isinstance(copied_artifacts, list) else []
    copied_identities = {
        (ref["path"], ref["sha256"], ref["role"])
        for item in copied_artifacts
        if (ref := _artifact_ref(item, expected_instance=source_instance)) is not None
    }
    bundle_identity = (
        build.offline_bundle_artifact["path"],
        build.offline_bundle_artifact["sha256"],
        build.offline_bundle_artifact["role"],
    )
    if bundle_identity not in copied_identities:
        return None, "The legacy artifact list omits the approved offline bundle."
    return build, None


__all__ = [
    "is_legacy_self_load_handoff_todo",
    "is_obsolete_self_load_handoff_record",
    "validate_legacy_self_load_handoff_binding",
]
