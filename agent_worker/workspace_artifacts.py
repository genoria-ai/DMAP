"""Workspace artifact inventory helpers shared by router and planner."""

from __future__ import annotations

import asyncio
import copy
import csv
import hashlib
import io
import json
import posixpath
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy import desc
from sqlalchemy import false
from sqlmodel import select

from contracts.code_design import (
    ArtifactBundle,
    CodeDesignArtifactRef,
    ReviewResult,
    StageInputManifest,
)
from contracts.lab_automation import (
    AlphaToolHardwareBindingV2,
    ProtocolActionDraftV2,
)
from contracts.enums import (
    CodeDesignArtifactRole,
    CodeDesignBundleKind,
    CodeDesignRunKind,
    CodeDesignStage,
)
from agent_worker.gene_assembly_phase_contract import (
    load_gene_assembly_phase_contract,
)
from agent_worker.skill_artifact_contract import (
    SkillArtifactContractError,
    classify_declared_artifact_content,
    classify_declared_artifact_path,
)
from infra.artifact_repo import list_session_objects, strip_session_prefix
from infra.automation_profile_capability import validate_confirmation_receipt
from infra.config import settings
from infra.database import async_session
from infra.r2_client import get_r2_client
from models.artifact import Artifact
from models.run import Run
from models.run_event import RunEvent
from models.session import Session

_REPO_ROOT = Path(__file__).resolve().parents[1]
_AUTOMATION_WORKFLOW_MANIFEST = (
    _REPO_ROOT / "skills" / "lab-automation-workflow" / "contracts" / "workflow.json"
)
_BUCKET_MOUNT_PREFIX = "/home/user/bucket/"
_DEFAULT_EVIDENCE_READ_BYTES = 1_000_000
_MAX_EVIDENCE_FILES = 5
_MAX_TEXT_PREVIEW_CHARS = 1800
_DNA_ALPHABET = set("ACGTUNRYSWKMBDHVN.-")
_PROTEIN_ALPHABET = set("ABCDEFGHIKLMNPQRSTVWXYZJUO*-")
_TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".json",
    ".csv",
    ".tsv",
    ".fa",
    ".fasta",
    ".fna",
    ".ffn",
    ".faa",
    ".frn",
    ".gb",
    ".gbk",
}
_FASTA_EXTENSIONS = {".fa", ".fasta", ".fna", ".ffn", ".faa", ".frn"}
_UPLOAD_DIGEST_KEY_RE = re.compile(
    r"^uploads/(?P<digest>[0-9a-f]{64})(?:/|$)",
    re.IGNORECASE,
)


@lru_cache(maxsize=1)
def load_automation_workflow_manifest() -> dict[str, Any]:
    """Load the machine-readable automation workflow manifest."""

    if not _AUTOMATION_WORKFLOW_MANIFEST.exists():
        return {}

    try:
        return json.loads(_AUTOMATION_WORKFLOW_MANIFEST.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_automation_artifact_entry_contract() -> dict[str, Any]:
    """Return the validated Skill-owned automation entry declaration."""

    manifest = load_automation_workflow_manifest()
    raw = manifest.get("artifact_entry_contract")
    if not isinstance(raw, dict):
        return {}
    contract = copy.deepcopy(raw)
    if contract.get("schema_version") != "workflow_artifact_entries.v1":
        raise SkillArtifactContractError(
            "unsupported lab-automation artifact entry contract"
        )
    entries = contract.get("entries")
    stage_inference = contract.get("stage_inference")
    if not isinstance(entries, list) or not isinstance(stage_inference, list):
        raise SkillArtifactContractError(
            "lab-automation artifact entry contract is malformed"
        )
    entry_ids: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise SkillArtifactContractError(
                f"artifact entry contract entries[{index}] must be an object"
            )
        entry_id = str(entry.get("id") or "").strip()
        start_skill = str(entry.get("start_skill") or "").strip()
        entry_type = str(entry.get("entry_artifact_type") or "").strip()
        presence = entry.get("presence_artifact_types")
        gate = entry.get("gate")
        if (
            not entry_id
            or entry_id in entry_ids
            or not start_skill
            or not entry_type
            or not isinstance(presence, list)
            or not presence
            or not all(str(item or "").strip() for item in presence)
            or not isinstance(gate, dict)
            or gate.get("kind")
            not in {
                "required_artifact_set",
                "reviewed_bundle",
                "reviewed_bundle_with_confirmation",
                "semantic_artifact",
            }
        ):
            raise SkillArtifactContractError(
                f"artifact entry contract entries[{index}] is malformed"
            )
        entry_ids.add(entry_id)
    for index, item in enumerate(stage_inference):
        if (
            not isinstance(item, dict)
            or not str(item.get("stage") or "").strip()
            or not isinstance(item.get("artifact_types"), list)
            or not item["artifact_types"]
        ):
            raise SkillArtifactContractError(
                f"artifact entry contract stage_inference[{index}] is malformed"
            )
    try:
        raw_bytes = _AUTOMATION_WORKFLOW_MANIFEST.read_bytes()
    except OSError as exc:
        raise SkillArtifactContractError(
            "lab-automation workflow manifest cannot be hash-bound"
        ) from exc
    contract["contract_ref"] = {
        "path": _AUTOMATION_WORKFLOW_MANIFEST.relative_to(_REPO_ROOT).as_posix(),
        "sha256": "sha256:" + hashlib.sha256(raw_bytes).hexdigest(),
    }
    return contract


def classify_artifact(relative_path: str) -> dict[str, Any] | None:
    """Classify one storage object without inferring intent from its filename.

    User uploads are always opaque input until the uploaded-input inspection
    Skill parses their content.  System outputs are identified only by an
    installed, hash-bound Skill declaration.  Unmatched legacy files stay
    visible to the workspace but carry no routing authority.
    """

    normalized = normalize_workspace_relative_path(relative_path)
    if not normalized:
        return None
    if normalized.startswith("uploads/"):
        return _untrusted_upload_artifact(
            normalized,
            reason="upload_provenance_unverified",
        )

    declared = classify_declared_artifact_path(normalized)
    if declared is None:
        return None
    return {**declared, "path": normalized}


def artifact_is_verified_user_upload(item: Any) -> bool:
    """Return whether an inventory item has persisted upload provenance.

    An ``uploads/`` prefix is only a storage namespace.  Sandbox code can write
    an object into that namespace, and legacy inventory callers can construct
    path-shaped dictionaries without any database backing.  Only the explicit
    metadata emitted by :func:`collect_artifact_inventory` after matching one
    current, non-deleted, session-owned ``Artifact`` row is authoritative.
    """

    if not isinstance(item, dict):
        return False
    return bool(
        item.get("type") == "user_upload"
        and item.get("source") == "user"
        and item.get("trust") == "high"
        and item.get("source_tool") == "user_upload"
        and item.get("provenance_verified") is True
        and item.get("ownership_verified") is True
        and item.get("is_current") is True
        and item.get("is_deleted") is False
        and item.get("routing_eligible") is False
    )


def _untrusted_upload_artifact(
    relative_path: str,
    *,
    reason: str,
) -> dict[str, Any]:
    """Build a visible but non-authoritative upload inventory item."""

    return {
        "type": "unclassified_artifact",
        "path": relative_path,
        "trust": "low",
        "stage": "unknown",
        "routing_eligible": False,
        "classification_authority": "upload_provenance_required",
        "classification_error": reason,
        "provenance_verified": False,
        "ownership_verified": False,
    }


async def load_current_user_upload_provenance(
    user_id: str,
    session_id: str,
    storage_keys: list[str],
) -> dict[str, dict[str, Any]]:
    """Load authoritative upload metadata for the current owned session.

    The object store is intentionally not an authority for user provenance.
    For every upload-shaped object, query all current, non-deleted Artifact rows
    in the owned Session.  Exactly one row with the literal
    ``source_tool == 'user_upload'`` is required; missing, non-upload, or
    ambiguous rows remain untrusted.  Deleted/non-current and foreign rows are
    excluded by the query and therefore cannot confer trust.
    """

    if not storage_keys:
        return {}
    try:
        user_uuid = UUID(str(user_id))
        session_uuid = UUID(str(session_id))
    except (TypeError, ValueError):
        return {
            key: {"status": "untrusted", "reason": "invalid_owner_identity"}
            for key in storage_keys
        }

    # De-duplicate while retaining deterministic order for stable SQL and tests.
    keys = list(dict.fromkeys(str(key) for key in storage_keys if str(key)))
    if not keys:
        return {}

    try:
        async with async_session() as db:
            stmt = (
                select(Artifact, Session)
                .join(Session, Session.id == Artifact.session_id)
                .where(
                    Artifact.session_id == session_uuid,
                    Artifact.storage_key.in_(keys),
                    Artifact.is_current.is_(True),
                    Artifact.is_deleted.is_(False),
                    Session.id == session_uuid,
                    Session.user_id == user_uuid,
                    Session.is_deleted.is_(False),
                )
            )
            result = await db.execute(stmt)
            try:
                rows = list(result.all())
            except AttributeError:
                # Lightweight adapters used by worker tests may expose only
                # ``scalars``; production SQLAlchemy exposes ``all`` here.
                rows = [(row, None) for row in result.scalars().all()]
    except Exception:
        # Inventory is used for routing.  A database outage must never turn a
        # path-shaped object into a user-provided input.
        return {
            key: {"status": "untrusted", "reason": "provenance_lookup_failed"}
            for key in keys
        }

    by_key: dict[str, list[Any]] = {key: [] for key in keys}
    for result_row in rows:
        try:
            row, owner = result_row[0], result_row[1]
        except (IndexError, TypeError):
            continue
        key = str(getattr(row, "storage_key", "") or "")
        if key in by_key:
            # Defensive checks protect tests/adapters that do not enforce SQL
            # predicates themselves and make the ownership/current boundary
            # explicit at the Python layer as well.
            if str(getattr(row, "session_id", "")) != str(session_uuid):
                continue
            if str(getattr(owner, "id", "")) != str(session_uuid):
                continue
            if str(getattr(owner, "user_id", "")) != str(user_uuid):
                continue
            if getattr(owner, "is_deleted", None) is not False:
                continue
            if getattr(row, "is_deleted", None) is not False:
                continue
            if getattr(row, "is_current", None) is not True:
                continue
            by_key[key].append(row)

    provenance: dict[str, dict[str, Any]] = {}
    for key in keys:
        matches = by_key.get(key) or []
        if len(matches) != 1:
            provenance[key] = {
                "status": "untrusted",
                "reason": (
                    "upload_metadata_missing"
                    if not matches
                    else "upload_metadata_conflict"
                ),
            }
            continue
        row = matches[0]
        if getattr(row, "source_tool", None) != "user_upload":
            provenance[key] = {
                "status": "untrusted",
                "reason": "upload_metadata_source_mismatch",
            }
            continue
        provenance[key] = {
            "status": "trusted",
            "artifact": row,
        }
    return provenance


def _classify_upload_inventory_item(
    relative_path: str,
    *,
    storage_key: str,
    object_size_bytes: int,
    provenance: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Classify an upload namespace object using only DB provenance."""

    state = provenance.get(storage_key)
    if not state or state.get("status") != "trusted":
        return _untrusted_upload_artifact(
            relative_path,
            reason=str((state or {}).get("reason") or "upload_metadata_missing"),
        )

    row = state.get("artifact")
    # The helper has already checked these fields, but keep the final
    # construction defensive in case an adapter returns malformed row objects.
    if row is None or getattr(row, "source_tool", None) != "user_upload":
        return _untrusted_upload_artifact(
            relative_path,
            reason="upload_metadata_source_mismatch",
        )
    persisted_size = getattr(row, "size_bytes", None)
    if (
        isinstance(persisted_size, bool)
        or not isinstance(persisted_size, int)
        or persisted_size < 0
        or persisted_size != object_size_bytes
    ):
        return _untrusted_upload_artifact(
            relative_path,
            reason="upload_metadata_size_mismatch",
        )
    return {
        "type": "user_upload",
        "path": relative_path,
        "source": "user",
        "trust": "high",
        "stage": "input",
        "routing_eligible": False,
        "classification_authority": "persisted_upload_artifact",
        "source_tool": "user_upload",
        "provenance_verified": True,
        "ownership_verified": True,
        "is_current": True,
        "is_deleted": False,
        "artifact_id": str(getattr(row, "id", "") or "") or None,
        "size_bytes": persisted_size,
    }


def _canonical_sha256(value: Any) -> str | None:
    """Normalize a persisted checksum to a lowercase ``sha256:`` reference."""

    text = str(value or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", text):
        text = "sha256:" + text
    if not _SHA256_REF_RE.fullmatch(text):
        return None
    return text


def _sha256_object_storage_bytes(storage_key: str) -> tuple[str, int] | None:
    """Stream one object and return its byte-derived SHA-256 and size."""

    try:
        client = get_r2_client()
        response = client.get_object(
            Bucket=settings.R2_GLOBAL_BUCKET,
            Key=storage_key,
        )
        body = response["Body"]
        digest = hashlib.sha256()
        total = 0
        iter_chunks = getattr(body, "iter_chunks", None)
        try:
            if callable(iter_chunks):
                try:
                    chunks = iter_chunks(chunk_size=1024 * 1024)
                except TypeError:
                    chunks = iter_chunks()
                for chunk in chunks:
                    if chunk:
                        chunk_bytes = bytes(chunk)
                        digest.update(chunk_bytes)
                        total += len(chunk_bytes)
            else:
                read = getattr(body, "read", None)
                if not callable(read):
                    return None
                while True:
                    chunk = read(1024 * 1024)
                    if not chunk:
                        break
                    chunk_bytes = bytes(chunk)
                    digest.update(chunk_bytes)
                    total += len(chunk_bytes)
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        return "sha256:" + digest.hexdigest(), total
    except Exception:
        return None


def verify_persisted_user_upload_bytes(
    storage_key: str,
    *,
    relative_path: str,
    object_size_bytes: int,
    object_sha256: Any,
    artifact_row: Any,
) -> bool:
    """Verify current bytes against immutable upload metadata and key digest."""

    persisted_checksum = _canonical_sha256(getattr(artifact_row, "checksum", None))
    if persisted_checksum is None:
        return False
    persisted_size = getattr(artifact_row, "size_bytes", None)
    if (
        isinstance(persisted_size, bool)
        or not isinstance(persisted_size, int)
        or persisted_size < 0
        or persisted_size != object_size_bytes
    ):
        return False

    # Direct uploads use a complete content digest in the storage key.  This
    # catches an object overwrite even if a later generic workspace sync has
    # (incorrectly) refreshed the mutable Artifact checksum field.
    digest_match = _UPLOAD_DIGEST_KEY_RE.match(str(relative_path or ""))
    if digest_match is not None:
        key_checksum = "sha256:" + digest_match.group("digest").lower()
        if key_checksum != persisted_checksum:
            return False

    observed_checksum = _canonical_sha256(object_sha256)
    observed_size = object_size_bytes
    if observed_checksum is None:
        streamed = _sha256_object_storage_bytes(storage_key)
        if streamed is None:
            return False
        observed_checksum, observed_size = streamed
    return observed_checksum == persisted_checksum and observed_size == persisted_size


def _classify_artifact_content(
    storage_key: str,
    relative_path: str,
    size_bytes: int,
) -> dict[str, Any] | None:
    """Recognize an exact Skill-declared JSON identity from current bytes."""

    if (
        relative_path.startswith("uploads/")
        or not relative_path.lower().endswith(".json")
        or size_bytes <= 0
        or size_bytes > _DEFAULT_EVIDENCE_READ_BYTES
    ):
        return None
    try:
        content = _read_object_bytes(
            storage_key,
            size_bytes,
            max_bytes=_DEFAULT_EVIDENCE_READ_BYTES,
        )
        if len(content) != size_bytes:
            return None
        payload = json.loads(content.decode("utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return None
    declared = classify_declared_artifact_content(payload)
    if declared is None:
        return None
    return {**declared, "path": relative_path}


def _merge_declared_artifact_identity(
    path_identity: dict[str, Any] | None,
    content_identity: dict[str, Any] | None,
    *,
    relative_path: str,
) -> dict[str, Any] | None:
    """Merge exact declaration evidence and close routing on disagreement."""

    if path_identity is None:
        return content_identity
    if content_identity is None:
        return path_identity
    if (
        path_identity.get("type") != content_identity.get("type")
        or path_identity.get("stage") != content_identity.get("stage")
    ):
        return {
            "type": "unclassified_artifact",
            "path": relative_path,
            "source": "system",
            "trust": "low",
            "stage": "unknown",
            "routing_eligible": False,
            "classification_authority": "conflicting_skill_artifact_contracts",
            "classification_error": "declared_path_content_identity_conflict",
        }
    merged = dict(path_identity)
    merged["classification_match"] = "declared_path_and_content"
    bindings = list(path_identity.get("artifact_contract_bindings") or [])
    for binding in content_identity.get("artifact_contract_bindings") or []:
        if binding not in bindings:
            bindings.append(binding)
    if bindings:
        merged["artifact_contract_bindings"] = bindings
    return merged


_SHA256_REF_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$", re.IGNORECASE)


def _valid_handoff_artifact_ref(value: Any) -> bool:
    return bool(
        isinstance(value, dict)
        and str(value.get("path") or "").strip()
        and _SHA256_REF_RE.fullmatch(str(value.get("sha256") or "").strip())
    )


def evaluate_design_handoff_protocol_entry(handoff: Any) -> dict[str, Any]:
    """Fail-closed content gate for the current vector-cloning protocol.

    A filename or a self-declared ready boolean is not enough.  This lightweight
    gate checks the minimum semantic fields before the strict protocol compiler
    performs full hash and scientific validation.
    """

    if not isinstance(handoff, dict):
        return {
            "protocol_entry_ready": False,
            "protocol_entry_blockers": ["design_handoff_invalid"],
            "assembly_mode": None,
        }

    gene_info = handoff.get("gene_info")
    gene_info = gene_info if isinstance(gene_info, dict) else {}
    design_trace = handoff.get("design_trace")
    design_trace = design_trace if isinstance(design_trace, dict) else {}
    construct_intent = handoff.get("construct_intent")
    construct_intent = construct_intent if isinstance(construct_intent, dict) else {}
    mode = str(
        handoff.get("assembly_mode")
        or gene_info.get("assembly_mode")
        or design_trace.get("assembly_mode")
        or construct_intent.get("mode")
        or ""
    ).strip()

    blockers: list[str] = []
    if mode == "gene_only_pca":
        blockers.append("gene_only_protocol_not_supported")
    elif mode != "vector_cloning":
        blockers.append("assembly_mode_unresolved")

    correction = handoff.get("error_correction")
    correction = correction if isinstance(correction, dict) else {}
    correction_refs = correction.get("correction_plan_artifacts")
    correction_refs = correction_refs if isinstance(correction_refs, list) else []
    recommended = correction.get("recommended")
    rounds = correction.get("rounds")
    correction_ready = bool(
        correction.get("status") == "verified"
        and correction.get("assessed") is True
        and isinstance(recommended, bool)
        and isinstance(rounds, int)
        and not isinstance(rounds, bool)
        and rounds >= 0
        and correction_refs
        and all(_valid_handoff_artifact_ref(ref) for ref in correction_refs)
    )
    if not correction_ready:
        blockers.append("error_correction_unresolved")
    elif recommended:
        # The controlled protocol chain supports exactly one reviewed T7E1
        # round.  Order generation has already bound the plan artifact and
        # marked whether its parameters match that productized contract; the
        # strict compiler performs the full parameter validation again.  Keep
        # unsupported/mixed schemas closed here without rejecting the supported
        # branch before the compiler can inspect it.
        round_assessment = correction.get("round_assessment")
        round_assessment = (
            round_assessment if isinstance(round_assessment, dict) else {}
        )
        if (
            rounds != 1
            or correction.get("protocol_schema")
            != "t7e1_correction_protocol.v1"
            or correction.get("protocol_productized") is not True
            or round_assessment.get("executable_rounds") != 1
        ):
            blockers.append("error_correction_branch_not_productized")
    elif rounds != 0:
        blockers.append("error_correction_invalid")

    vector = handoff.get("vector")
    vector = vector if isinstance(vector, dict) else {}
    vector_ready = bool(
        vector.get("status") == "verified"
        and str(vector.get("name") or "").strip()
        and isinstance(vector.get("length_bp"), int)
        and not isinstance(vector.get("length_bp"), bool)
        and int(vector["length_bp"]) > 0
        and _valid_handoff_artifact_ref(vector.get("homology_junction_artifact"))
    )
    if not vector_ready:
        blockers.append("vector_unresolved")

    readiness = handoff.get("readiness")
    readiness = readiness if isinstance(readiness, dict) else {}
    if readiness.get("protocol_entry_ready") is not True:
        blockers.append("protocol_entry_ready_not_asserted")

    automation_readiness = handoff.get("automation_readiness")
    automation_readiness = (
        automation_readiness if isinstance(automation_readiness, dict) else {}
    )
    automation_blockers = automation_readiness.get("blockers")
    if (
        automation_readiness.get("ready_for_automation") is not True
        or not isinstance(automation_blockers, list)
        or automation_blockers
    ):
        blockers.append("automation_readiness_not_asserted")

    protocol_validation = handoff.get("protocol_entry_validation")
    protocol_validation = (
        protocol_validation if isinstance(protocol_validation, dict) else {}
    )
    protocol_validation_blockers = protocol_validation.get("blockers")
    if (
        protocol_validation.get("status") != "ready"
        or not isinstance(protocol_validation_blockers, list)
        or protocol_validation_blockers
    ):
        blockers.append("protocol_entry_validation_not_ready")

    blockers = list(dict.fromkeys(blockers))
    return {
        "protocol_entry_ready": not blockers,
        "protocol_entry_blockers": blockers,
        "assembly_mode": mode or None,
    }


def _load_design_handoff_entry_metadata(
    storage_key: str,
    size_bytes: int,
) -> dict[str, Any]:
    """Read and evaluate one handoff without trusting its filename.

    Inventory collection is used by deterministic routing, so any storage,
    size, decoding, or JSON error must keep the automation entry closed.
    """

    if size_bytes <= 0 or size_bytes > _DEFAULT_EVIDENCE_READ_BYTES:
        return {
            "protocol_entry_ready": False,
            "protocol_entry_blockers": ["design_handoff_unreadable"],
            "assembly_mode": None,
        }

    try:
        payload = _read_object_bytes(
            storage_key,
            size_bytes,
            max_bytes=_DEFAULT_EVIDENCE_READ_BYTES,
        )
        if len(payload) < size_bytes:
            raise ValueError("design handoff was truncated while reading")
        handoff = json.loads(payload.decode("utf-8-sig"))
    except Exception:
        return {
            "protocol_entry_ready": False,
            "protocol_entry_blockers": ["design_handoff_unreadable"],
            "assembly_mode": None,
        }

    return {
        **evaluate_design_handoff_protocol_entry(handoff),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size_bytes": size_bytes,
        "content_hash_verified": True,
    }


def _routing_marker_is_verified(item: dict[str, Any], marker: str) -> bool:
    return bool(
        item.get("source") == "system"
        and item.get("trust") == "high"
        and item.get(marker) in {True, "true"}
    )


def _artifact_is_routing_eligible(item: dict[str, Any]) -> bool:
    """Return whether an artifact has non-legacy system classification."""

    return bool(
        item.get("source") == "system"
        and item.get("trust") == "high"
        and item.get("routing_eligible") is not False
        and item.get("classification_authority") != "legacy_filename_adapter"
    )


def _routing_persisted_ref(
    item: dict[str, Any],
) -> CodeDesignArtifactRef | None:
    try:
        return CodeDesignArtifactRef.model_validate(
            item.get("code_design_artifact_ref")
        )
    except Exception:
        return None


def _routing_item_for_ref(
    artifact_inventory: list[dict[str, Any]],
    ref: CodeDesignArtifactRef,
    *,
    artifact_type: str,
) -> dict[str, Any] | None:
    ref_path = normalize_workspace_relative_path(ref.path)
    matches = [
        item
        for item in artifact_inventory
        if item.get("type") == artifact_type
        and _artifact_is_routing_eligible(item)
        and normalize_workspace_relative_path(item.get("path")) == ref_path
        and item.get("sha256") == ref.sha256
        and item.get("size_bytes") == ref.size_bytes
    ]
    return matches[0] if len(matches) == 1 else None


def _routing_same_ref_identity(
    left: CodeDesignArtifactRef,
    right: CodeDesignArtifactRef,
) -> bool:
    return bool(
        normalize_workspace_relative_path(left.path)
        == normalize_workspace_relative_path(right.path)
        and left.role == right.role
        and left.sha256 == right.sha256
        and left.size_bytes == right.size_bytes
    )


def _routing_review_input_ref(
    pair: dict[str, Any],
    artifact_inventory: list[dict[str, Any]],
    *,
    role: CodeDesignArtifactRole,
    artifact_type: str,
) -> tuple[CodeDesignArtifactRef, dict[str, Any]] | None:
    refs: list[CodeDesignArtifactRef] = []
    for payload in pair["bundle_item"].get("review_input_artifacts") or []:
        try:
            ref = CodeDesignArtifactRef.model_validate(payload)
        except Exception:
            continue
        if ref.role == role:
            refs.append(ref)
    if len(refs) != 1:
        return None
    ref = refs[0]
    if dict(ref.metadata or {}).get("workflow_id") != pair["workflow_id"]:
        return None
    item = _routing_item_for_ref(
        artifact_inventory,
        ref,
        artifact_type=artifact_type,
    )
    return (ref, item) if item is not None else None


def _routing_verified_review_pairs(
    artifact_inventory: list[dict[str, Any]],
    *,
    bundle_type: str,
    review_type: str,
    expected_stage: CodeDesignStage,
) -> list[dict[str, Any]]:
    """Return exact DB-verified bundle/approval pairs, never type-only pairs."""

    bundles = [
        item
        for item in artifact_inventory
        if item.get("type") == bundle_type
        and _routing_marker_is_verified(item, "provenance_verified")
    ]
    reviews = [
        item
        for item in artifact_inventory
        if item.get("type") == review_type
        and _routing_marker_is_verified(item, "provenance_verified")
    ]
    pairs: list[dict[str, Any]] = []
    for bundle_item in bundles:
        bundle_ref = _routing_persisted_ref(bundle_item)
        if (
            bundle_ref is None
            or bundle_ref.role != CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST
            or bundle_ref.stage != expected_stage
            or _routing_item_for_ref(
                artifact_inventory,
                bundle_ref,
                artifact_type=bundle_type,
            )
            is not bundle_item
        ):
            continue
        bundle_meta = dict(bundle_ref.metadata or {})
        current_bundle_meta = dict(bundle_item.get("metadata") or {})
        workflow_id = str(bundle_meta.get("workflow_id") or "").strip()
        bundle_id = str(bundle_meta.get("bundle_id") or "").strip()
        reviewer_run_id = str(bundle_item.get("reviewer_run_id") or "").strip()
        if (
            not workflow_id
            or not bundle_id
            or not reviewer_run_id
            or bundle_meta.get("stage") != expected_stage.value
            or bundle_meta.get("kind") != CodeDesignBundleKind.STAGE_OUTPUT.value
            or bundle_meta.get("frozen") is not True
            or current_bundle_meta.get("workflow_id") != workflow_id
            or current_bundle_meta.get("bundle_id") != bundle_id
            or current_bundle_meta.get("stage") != expected_stage.value
            or current_bundle_meta.get("kind")
            != CodeDesignBundleKind.STAGE_OUTPUT.value
            or current_bundle_meta.get("frozen") is not True
        ):
            continue
        input_bundle_refs: list[CodeDesignArtifactRef] = []
        for payload in bundle_item.get("review_input_artifacts") or []:
            try:
                ref = CodeDesignArtifactRef.model_validate(payload)
            except Exception:
                continue
            if ref.role == CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST:
                input_bundle_refs.append(ref)
        if (
            len(input_bundle_refs) != 1
            or not _routing_same_ref_identity(input_bundle_refs[0], bundle_ref)
        ):
            continue

        for review_item in reviews:
            if review_item.get("reviewer_run_id") != reviewer_run_id:
                continue
            review_ref = _routing_persisted_ref(review_item)
            if (
                review_ref is None
                or review_ref.role != CodeDesignArtifactRole.REVIEW_RESULT
                or review_ref.stage != expected_stage
                or review_ref.producer_run_id != reviewer_run_id
                or _routing_item_for_ref(
                    artifact_inventory,
                    review_ref,
                    artifact_type=review_type,
                )
                is not review_item
            ):
                continue
            try:
                review = ReviewResult.model_validate(
                    {
                        key: value
                        for key, value in dict(review_ref.metadata or {}).items()
                        if key != "workflow_type"
                    }
                )
            except Exception:
                continue
            current_review_meta = dict(review_item.get("metadata") or {})
            if (
                review.workflow_id != workflow_id
                or review.reviewer_run_id != reviewer_run_id
                or review.decision.value != "approved"
                or review.reviewed_bundle_id != bundle_id
                or review.approved_bundle_id != bundle_id
                or review.reviewed_bundle_sha256 != bundle_ref.sha256
                or review.approved_bundle_sha256 != bundle_ref.sha256
                or current_review_meta.get("workflow_id") != workflow_id
                or current_review_meta.get("reviewer_run_id") != reviewer_run_id
                or current_review_meta.get("reviewed_bundle_id") != bundle_id
                or current_review_meta.get("approved_bundle_id") != bundle_id
                or current_review_meta.get("reviewed_bundle_sha256")
                != bundle_ref.sha256
                or current_review_meta.get("approved_bundle_sha256")
                != bundle_ref.sha256
            ):
                continue
            pairs.append(
                {
                    "workflow_id": workflow_id,
                    "bundle_id": bundle_id,
                    "bundle_sha256": bundle_ref.sha256,
                    "reviewer_run_id": reviewer_run_id,
                    "bundle_item": bundle_item,
                    "bundle_ref": bundle_ref,
                    "review_item": review_item,
                    "review_ref": review_ref,
                }
            )
    return pairs


def _routing_confirmation_sets(
    artifact_inventory: list[dict[str, Any]],
    *,
    pair: dict[str, Any],
    review_inputs: dict[str, tuple[CodeDesignArtifactRef, dict[str, Any]]],
    declaration: dict[str, Any],
) -> list[dict[str, Any]]:
    """Bind one reviewed bundle to its Skill-declared confirmation triple."""

    receipt_type = str(declaration.get("receipt_type") or "").strip()
    hardware_type = str(declaration.get("hardware_type") or "").strip()
    draft_type = str(declaration.get("draft_type") or "").strip()
    try:
        receipt_role = CodeDesignArtifactRole(
            str(declaration.get("receipt_role") or "")
        )
        hardware_role = CodeDesignArtifactRole(
            str(declaration.get("hardware_role") or "")
        )
        draft_role = CodeDesignArtifactRole(
            str(declaration.get("draft_role") or "")
        )
    except ValueError as exc:
        raise SkillArtifactContractError(
            "automation confirmation entry declares an unknown artifact role"
        ) from exc
    manual_key = str(declaration.get("manual_input_key") or "").strip()
    parameter_key = str(declaration.get("parameter_input_key") or "").strip()
    if (
        not receipt_type
        or not hardware_type
        or not draft_type
        or manual_key not in review_inputs
        or parameter_key not in review_inputs
    ):
        raise SkillArtifactContractError(
            "automation confirmation entry lacks declared artifact bindings"
        )
    manual_ref = review_inputs[manual_key][0]
    parameter_ref = review_inputs[parameter_key][0]

    receipts = [
        item
        for item in artifact_inventory
        if item.get("type") == receipt_type
        and _routing_marker_is_verified(item, "confirmation_verified")
    ]
    result: list[dict[str, Any]] = []
    for receipt_item in receipts:
        receipt_ref = _routing_persisted_ref(receipt_item)
        receipt_meta = dict(receipt_item.get("metadata") or {})
        receipt_ref_meta = dict(receipt_ref.metadata or {}) if receipt_ref else {}
        confirmation_run_id = str(
            receipt_item.get("confirmation_run_id") or ""
        ).strip()
        confirmation_ref = str(receipt_meta.get("confirmation_ref") or "").strip()
        if (
            receipt_ref is None
            or receipt_ref.role != receipt_role
            or _routing_item_for_ref(
                artifact_inventory,
                receipt_ref,
                artifact_type=receipt_type,
            )
            is not receipt_item
            or not confirmation_run_id
            or not confirmation_ref
            or receipt_meta.get("workflow_id") != pair["workflow_id"]
            or receipt_meta.get("source_review_run_id")
            != pair["reviewer_run_id"]
            or receipt_meta.get("reviewed_bundle_id") != pair["bundle_id"]
            or receipt_meta.get("reviewed_bundle_sha256")
            != pair["bundle_sha256"]
            or receipt_meta.get("confirmation_run_id") != confirmation_run_id
            or receipt_ref_meta.get("workflow_id") != pair["workflow_id"]
            or receipt_ref_meta.get("confirmation_ref") != confirmation_ref
        ):
            continue

        def _confirmed_items(
            artifact_type: str,
            role: CodeDesignArtifactRole,
        ) -> list[tuple[dict[str, Any], CodeDesignArtifactRef]]:
            matches: list[tuple[dict[str, Any], CodeDesignArtifactRef]] = []
            for item in artifact_inventory:
                if (
                    item.get("type") != artifact_type
                    or not _routing_marker_is_verified(
                        item, "confirmation_verified"
                    )
                    or item.get("confirmation_run_id") != confirmation_run_id
                ):
                    continue
                ref = _routing_persisted_ref(item)
                ref_meta = dict(ref.metadata or {}) if ref else {}
                if (
                    ref is not None
                    and ref.role == role
                    and ref_meta.get("workflow_id") == pair["workflow_id"]
                    and ref_meta.get("confirmation_ref") == confirmation_ref
                    and _routing_item_for_ref(
                        artifact_inventory,
                        ref,
                        artifact_type=artifact_type,
                    )
                    is item
                ):
                    matches.append((item, ref))
            return matches

        hardware = _confirmed_items(
            hardware_type,
            hardware_role,
        )
        drafts = _confirmed_items(
            draft_type,
            draft_role,
        )
        if len(hardware) != 1 or len(drafts) != 1:
            continue
        hardware_item, hardware_ref = hardware[0]
        draft_item, draft_ref = drafts[0]
        draft_meta = dict(draft_item.get("metadata") or {})
        bindings = receipt_item.get("confirmation_artifacts")
        bindings = bindings if isinstance(bindings, dict) else {}
        hardware_binding = bindings.get("hardware_binding")
        draft_binding = bindings.get("protocol_action_draft")
        if (
            draft_meta.get("protocol_parameter_manifest_sha256")
            != parameter_ref.sha256
            or draft_meta.get("manual_sop_sha256") != manual_ref.sha256
            or draft_meta.get("hardware_binding_sha256") != hardware_ref.sha256
            or not isinstance(hardware_binding, dict)
            or normalize_workspace_relative_path(hardware_binding.get("path"))
            != normalize_workspace_relative_path(hardware_ref.path)
            or hardware_binding.get("sha256") != hardware_ref.sha256
            or not isinstance(draft_binding, dict)
            or normalize_workspace_relative_path(draft_binding.get("path"))
            != normalize_workspace_relative_path(draft_ref.path)
            or draft_binding.get("sha256") != draft_ref.sha256
        ):
            continue
        result.append(
            {
                "confirmation_run_id": confirmation_run_id,
                "confirmation_ref": confirmation_ref,
                "hardware_item": hardware_item,
                "draft_item": draft_item,
                "receipt_item": receipt_item,
            }
        )
    return result


def _routing_reviewed_entry_sets(
    artifact_inventory: list[dict[str, Any]],
    entry: dict[str, Any],
) -> list[dict[str, Any]]:
    """Resolve one reviewed-bundle entry from its Skill-owned declaration."""

    gate = entry.get("gate")
    gate = gate if isinstance(gate, dict) else {}
    try:
        expected_stage = CodeDesignStage(str(gate.get("code_design_stage") or ""))
    except ValueError as exc:
        raise SkillArtifactContractError(
            "reviewed artifact entry declares an unknown code-design stage"
        ) from exc
    bundle_type = str(gate.get("bundle_type") or "").strip()
    review_type = str(gate.get("review_type") or "").strip()
    raw_inputs = gate.get("review_inputs")
    if not bundle_type or not review_type or not isinstance(raw_inputs, list):
        raise SkillArtifactContractError(
            "reviewed artifact entry lacks bundle or review declarations"
        )

    candidates: list[dict[str, Any]] = []
    for pair in _routing_verified_review_pairs(
        artifact_inventory,
        bundle_type=bundle_type,
        review_type=review_type,
        expected_stage=expected_stage,
    ):
        selected_inputs: dict[
            str, tuple[CodeDesignArtifactRef, dict[str, Any]]
        ] = {}
        bundle_meta = dict(pair["bundle_ref"].metadata or {})
        valid_inputs = True
        for index, raw_input in enumerate(raw_inputs):
            if not isinstance(raw_input, dict):
                raise SkillArtifactContractError(
                    f"reviewed artifact entry input[{index}] must be an object"
                )
            key = str(raw_input.get("key") or "").strip()
            artifact_type = str(raw_input.get("artifact_type") or "").strip()
            try:
                role = CodeDesignArtifactRole(str(raw_input.get("role") or ""))
            except ValueError as exc:
                raise SkillArtifactContractError(
                    "reviewed artifact entry declares an unknown artifact role"
                ) from exc
            if not key or key in selected_inputs or not artifact_type:
                raise SkillArtifactContractError(
                    "reviewed artifact entry has malformed input declarations"
                )
            selected = _routing_review_input_ref(
                pair,
                artifact_inventory,
                role=role,
                artifact_type=artifact_type,
            )
            if selected is None:
                valid_inputs = False
                break
            bundle_sha256_field = str(
                raw_input.get("bundle_sha256_field") or ""
            ).strip()
            if (
                bundle_sha256_field
                and bundle_meta.get(bundle_sha256_field) != selected[0].sha256
            ):
                valid_inputs = False
                break
            selected_inputs[key] = selected
        if not valid_inputs:
            continue
        if gate.get("kind") == "reviewed_bundle_with_confirmation":
            confirmation_declaration = gate.get("confirmation")
            if not isinstance(confirmation_declaration, dict):
                raise SkillArtifactContractError(
                    "reviewed artifact entry requires a confirmation declaration"
                )
            for confirmation in _routing_confirmation_sets(
                artifact_inventory,
                pair=pair,
                review_inputs=selected_inputs,
                declaration=confirmation_declaration,
            ):
                candidates.append(
                    {**pair, "review_inputs": selected_inputs, **confirmation}
                )
        else:
            candidates.append({**pair, "review_inputs": selected_inputs})
    return candidates


def build_entry_hints(
    artifact_inventory: list[dict[str, Any]],
) -> tuple[list[dict[str, str]], list[str]]:
    """Resolve legal automation entries from the installed workflow contract."""

    contract = load_automation_artifact_entry_contract()
    if not contract:
        return [], []
    workflow = str(
        load_automation_workflow_manifest().get("workflow") or ""
    ).strip()
    if not workflow:
        raise SkillArtifactContractError(
            "lab-automation workflow manifest lacks a workflow identity"
        )

    available_types = {
        str(item.get("type") or "")
        for item in artifact_inventory
        if str(item.get("type") or "")
    }
    entries: list[dict[str, str]] = []
    constraints: list[str] = []
    seen_start_skills: set[str] = set()

    def _items_for_type(artifact_type: str) -> list[dict[str, Any]]:
        return [
            item
            for item in artifact_inventory
            if item.get("type") == artifact_type
            and item.get("path")
            and _artifact_is_routing_eligible(item)
        ]

    def _append_entry(
        artifact: str,
        start_skill: str,
        *,
        provenance: dict[str, Any] | None = None,
    ) -> None:
        if start_skill in seen_start_skills:
            return
        seen_start_skills.add(start_skill)
        entry: dict[str, str] = {
            "artifact": artifact,
            "workflow": workflow,
            "start_skill": start_skill,
            "entry_contract_path": str(contract["contract_ref"]["path"]),
            "entry_contract_sha256": str(contract["contract_ref"]["sha256"]),
        }
        inventory_item = next(
            (
                item
                for item in artifact_inventory
                if str(item.get("path") or "") == artifact
            ),
            None,
        )
        if inventory_item is not None:
            for key in ("sha256", "source", "trust"):
                value = inventory_item.get(key)
                if value:
                    entry[key] = str(value)
        for key, value in (provenance or {}).items():
            if value is not None and str(value).strip():
                entry[key] = str(value)
        entries.append(entry)

    for declared_entry in contract["entries"]:
        start_skill = str(declared_entry["start_skill"])
        entry_type = str(declared_entry["entry_artifact_type"])
        gate = declared_entry["gate"]
        gate_kind = str(gate["kind"])
        copy_block = declared_entry.get("constraints")
        copy_block = copy_block if isinstance(copy_block, dict) else {}
        presence_types = {
            str(item) for item in declared_entry["presence_artifact_types"]
        }

        if gate_kind in {"reviewed_bundle", "reviewed_bundle_with_confirmation"}:
            resolved = _routing_reviewed_entry_sets(
                artifact_inventory,
                declared_entry,
            )
            if len(resolved) == 1:
                current = resolved[0]
                provenance = {
                    key: current.get(key)
                    for key in (
                        "workflow_id",
                        "bundle_id",
                        "bundle_sha256",
                        "reviewer_run_id",
                        "confirmation_run_id",
                    )
                }
                _append_entry(
                    str(current["bundle_item"].get("path") or ""),
                    start_skill,
                    provenance=provenance,
                )
            elif len(resolved) > 1:
                message = str(copy_block.get("ambiguous") or "").strip()
                if message:
                    constraints.append(message)
            elif available_types.intersection(presence_types):
                message = str(copy_block.get("incomplete") or "").strip()
                if message:
                    constraints.append(message)
            continue

        if gate_kind == "required_artifact_set":
            required = {
                str(item) for item in gate.get("required_artifact_types") or []
            }
            eligible_types = {
                artifact_type
                for artifact_type in required
                if _items_for_type(artifact_type)
            }
            if required and required <= eligible_types:
                entry_items = _items_for_type(entry_type)
                if len(entry_items) == 1:
                    _append_entry(
                        str(entry_items[0].get("path") or ""), start_skill
                    )
                elif len(entry_items) > 1:
                    message = str(copy_block.get("ambiguous") or "").strip()
                    if message:
                        constraints.append(message)
            elif available_types.intersection(presence_types):
                message = str(copy_block.get("incomplete") or "").strip()
                if message:
                    constraints.append(message)
            continue

        if gate_kind == "semantic_artifact":
            ready_field = str(gate.get("ready_field") or "").strip()
            blockers_field = str(gate.get("blockers_field") or "").strip()
            artifact_items = _items_for_type(entry_type)
            ready_items = [
                item
                for item in artifact_items
                if item.get(ready_field) in {True, "true"}
                and not item.get(blockers_field)
            ]
            if len(ready_items) == 1:
                _append_entry(
                    str(ready_items[0].get("path") or ""), start_skill
                )
            elif len(ready_items) > 1:
                message = str(copy_block.get("ambiguous") or "").strip()
                if message:
                    constraints.append(message)
            elif artifact_items:
                blocker_codes = sorted(
                    {
                        str(code)
                        for item in artifact_items
                        for code in (item.get(blockers_field) or [])
                        if str(code).strip()
                    }
                )
                fallback = str(gate.get("unready_code") or "").strip()
                if not blocker_codes and fallback:
                    blocker_codes = [fallback]
                prefix = str(copy_block.get("incomplete_prefix") or "").strip()
                if prefix:
                    constraints.append(prefix + ",".join(blocker_codes))

    for rule in contract.get("non_entry_constraints") or []:
        if not isinstance(rule, dict):
            continue
        present = {str(item) for item in rule.get("when_all_present") or []}
        absent = {str(item) for item in rule.get("when_all_absent") or []}
        if present <= available_types and not available_types.intersection(absent):
            message = str(rule.get("message") or "").strip()
            if message:
                constraints.append(message)

    return entries, list(dict.fromkeys(constraints))


def build_phase_hints(artifact_inventory: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Expose only the currently eligible machine phase from durable artifacts.

    Future phases are deliberately absent.  The Planner composes one contextual
    Todo after reading the selected node skill; this inventory helper must not
    smuggle a prebuilt workflow plan or user-visible phase names into its prompt.
    """

    entry_hints, _ = build_entry_hints(artifact_inventory)
    manifest = load_automation_workflow_manifest()
    phases = manifest.get("phases") or []
    phase_hints: list[dict[str, Any]] = []

    for entry in entry_hints:
        if entry.get("workflow") != "lab-automation-workflow":
            continue

        start_skill = entry.get("start_skill")
        start_index = next(
            (idx for idx, phase in enumerate(phases) if phase.get("skill") == start_skill),
            None,
        )
        if start_index is None:
            continue
        phase = phases[start_index] if start_index < len(phases) else None
        if isinstance(phase, dict):
            eligible_phase = {
                "id": phase.get("id"),
                "skill": phase.get("skill"),
                "review_type": phase.get("review_type"),
                "expected_outputs": phase.get("expected_outputs") or [],
                "position": start_index + 1,
            }
            phase_hints.append(
                {
                    "workflow": entry.get("workflow"),
                    "entry_artifact": entry.get("artifact"),
                    "start_skill": start_skill,
                    "active_phase": eligible_phase["id"],
                    "eligible_phase": eligible_phase,
                    "total_phases": len(phases),
                }
            )

    return phase_hints


def summarize_phase_hints(phase_hints: list[dict[str, Any]]) -> dict[str, Any]:
    """Extract the nearest phase hint into a stable top-level structure."""

    if not phase_hints:
        return {
            "workflow_name": None,
            "phase_hint": None,
            "remaining_phases": [],
        }

    first_hint = phase_hints[0]
    return {
        "workflow_name": first_hint.get("workflow"),
        "phase_hint": first_hint.get("eligible_phase"),
        # Retain the key for serialized-state compatibility without exposing a
        # scheduler-authored future plan.
        "remaining_phases": [],
    }


def infer_workflow_stage(artifact_inventory: list[dict[str, str]]) -> str:
    """Infer the workflow stage using the installed Skill declaration."""

    available_types = {
        str(item.get("type") or "")
        for item in artifact_inventory
        if item.get("source") == "system"
        and item.get("trust") == "high"
        and item.get("routing_eligible") is not False
    }
    contract = load_automation_artifact_entry_contract()
    for declaration in contract.get("stage_inference") or []:
        declared_types = {
            str(item) for item in declaration.get("artifact_types") or []
        }
        if available_types.intersection(declared_types):
            return str(declaration.get("stage") or "unknown")
    return "unknown"


def _truncate_text(text: str, limit: int = 180) -> str:
    normalized = " ".join((text or "").split())
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 1] + "…"


def normalize_workspace_relative_path(path: str | None) -> str:
    """Normalize a user/model supplied workspace path into a safe session path."""

    raw = str(path or "").strip()
    if not raw:
        return ""
    if raw.startswith(_BUCKET_MOUNT_PREFIX):
        raw = raw[len(_BUCKET_MOUNT_PREFIX) :]
    raw = raw.lstrip("/")
    normalized = posixpath.normpath(raw)
    if normalized in {"", "."} or normalized.startswith("../") or normalized == "..":
        return ""
    return normalized


def _extension_for_path(path: str) -> str:
    name = path.rsplit("/", 1)[-1].lower()
    if "." not in name:
        return ""
    return "." + name.rsplit(".", 1)[-1]


def _decode_text(data: bytes) -> tuple[str, str, bool]:
    for encoding in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            return data.decode(encoding), encoding, False
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "utf-8-replace", True


def _sequence_kind(seq: str) -> str:
    clean = re.sub(r"[^A-Za-z*.-]", "", seq or "").upper().replace("U", "T")
    clean = clean.replace("-", "").replace(".", "")
    if not clean:
        return "unknown"
    chars = set(clean)
    if chars <= _DNA_ALPHABET:
        return "dna"
    if chars <= _PROTEIN_ALPHABET:
        return "protein"
    return "unknown"


def _gc_percent(seq: str) -> float | None:
    clean = re.sub(r"[^ACGTUacgtu]", "", seq or "").upper().replace("U", "T")
    if not clean:
        return None
    return round((clean.count("G") + clean.count("C")) * 100 / len(clean), 2)


def _looks_like_plain_sequence_text(text: str) -> bool:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return False
    if any(" " in line or "\t" in line for line in lines):
        return False
    joined = "".join(lines)
    if not re.fullmatch(r"[A-Za-z*.\-]+", joined or ""):
        return False
    return len(joined) >= 20 and _sequence_kind(joined) != "unknown"


def _parse_fasta_summary(text: str, *, truncated: bool) -> dict[str, Any] | None:
    records: list[dict[str, Any]] = []
    current_header: str | None = None
    chunks: list[str] = []

    def _flush() -> None:
        nonlocal current_header, chunks
        if current_header is None and not chunks:
            return
        sequence = re.sub(r"\s+", "", "".join(chunks))
        if not sequence:
            current_header = None
            chunks = []
            return
        records.append(
            {
                "header": _truncate_text(current_header or "unnamed_sequence", 160),
                "length_observed": len(sequence),
                **({"sequence_sha256": hashlib.sha256(sequence.encode("utf-8")).hexdigest()} if not truncated else {}),
                "sequence_type": _sequence_kind(sequence),
                "gc_percent": _gc_percent(sequence),
                "preview_start": sequence[:40],
                "preview_end": sequence[-40:] if len(sequence) > 40 else "",
            }
        )
        current_header = None
        chunks = []

    has_header = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(">"):
            has_header = True
            _flush()
            current_header = stripped[1:].strip() or "unnamed_sequence"
            continue
        if has_header or re.fullmatch(r"[A-Za-z*.\-\s]+", stripped):
            chunks.append(stripped)
    _flush()

    if not records:
        clean = re.sub(r"\s+", "", text)
        if len(clean) >= 20 and _sequence_kind(clean) != "unknown":
            records.append(
                {
                    "header": "plain_sequence",
                    "length_observed": len(clean),
                    **({"sequence_sha256": hashlib.sha256(clean.encode("utf-8")).hexdigest()} if not truncated else {}),
                    "sequence_type": _sequence_kind(clean),
                    "gc_percent": _gc_percent(clean),
                    "preview_start": clean[:40],
                    "preview_end": clean[-40:] if len(clean) > 40 else "",
                }
            )

    if not records:
        return None

    type_counts = Counter(record["sequence_type"] for record in records)
    return {
        "format": "fasta_or_plain_sequence",
        "record_count": len(records),
        "sequence_type": type_counts.most_common(1)[0][0],
        "total_length_observed": sum(int(r["length_observed"]) for r in records),
        "length_may_be_truncated": bool(truncated),
        "records": records[:5],
    }


def _summarize_json_text(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except Exception:
        return None

    if isinstance(data, dict):
        keys = list(data.keys())[:30]
        selected: dict[str, Any] = {}
        for key in (
            "gene_id",
            "gene_slug",
            "accession",
            "organism",
            "host",
            "sequence_type",
            "length",
            "assembly_strategy",
            "strategy",
            "variant",
        ):
            if key in data and isinstance(data[key], (str, int, float, bool, type(None))):
                selected[key] = data[key]
        from agent_worker.vector_request_context import device_scope_fact
        scope_fact = device_scope_fact(data)
        return {
            "format": "json",
            "top_level_type": "object",
            "top_level_keys": keys,
            "selected_scalar_fields": selected,
            **({"device_scope_fact": scope_fact} if scope_fact else {}),
        }

    if isinstance(data, list):
        return {
            "format": "json",
            "top_level_type": "array",
            "item_count": len(data),
            "first_item_type": type(data[0]).__name__ if data else None,
            "first_item_keys": list(data[0].keys())[:20] if data and isinstance(data[0], dict) else [],
        }

    return {"format": "json", "top_level_type": type(data).__name__}


def _summarize_table_text(text: str, *, suffix: str) -> dict[str, Any] | None:
    sample = "\n".join(text.splitlines()[:30])
    if not sample.strip():
        return None
    delimiter = "\t" if suffix == ".tsv" else ","
    try:
        reader = csv.DictReader(io.StringIO(sample), delimiter=delimiter)
        headers = list(reader.fieldnames or [])
        rows = []
        for idx, row in enumerate(reader):
            if idx >= 3:
                break
            rows.append({str(k): _truncate_text(str(v), 80) for k, v in row.items()})
        if not headers:
            return None
        return {
            "format": "tsv" if suffix == ".tsv" else "csv",
            "headers": headers[:30],
            "sample_rows": rows,
        }
    except Exception:
        return None


def _read_object_bytes(storage_key: str, size_bytes: int, max_bytes: int) -> bytes:
    client = get_r2_client()
    read_limit = max(1, min(max_bytes, _DEFAULT_EVIDENCE_READ_BYTES))
    kwargs: dict[str, Any] = {
        "Bucket": settings.R2_GLOBAL_BUCKET,
        "Key": storage_key,
    }
    if size_bytes > read_limit:
        kwargs["Range"] = f"bytes=0-{read_limit - 1}"
    obj = client.get_object(**kwargs)
    return obj["Body"].read(read_limit)


def read_workspace_file_content(
    user_id: str,
    session_id: str,
    path: str,
    *,
    max_bytes: int = 5_000_000,
) -> str | None:
    """Return the FULL decoded text content of one workspace file, or None if absent.

    Unlike inspect_workspace_file_evidence (a bounded, prompt-safe summary capped at
    the evidence read limit), this returns the raw content up to `max_bytes` — used for
    deterministic device delivery, which must POST the complete output_protocol.json.
    """
    relative_path = normalize_workspace_relative_path(path)
    if not user_id or not session_id or not relative_path:
        return None
    objects = list_session_objects(user_id, session_id)
    for storage_key, meta in objects.items():
        if strip_session_prefix(storage_key, user_id, session_id) == relative_path:
            try:
                client = get_r2_client()
                obj = client.get_object(
                    Bucket=settings.R2_GLOBAL_BUCKET, Key=storage_key
                )
                data = obj["Body"].read(max_bytes)
            except Exception:
                return None
            text, _enc, _err = _decode_text(data)
            return text
    return None


def inspect_workspace_file_evidence(
    user_id: str,
    session_id: str,
    path: str,
    *,
    max_bytes: int = _DEFAULT_EVIDENCE_READ_BYTES,
) -> dict[str, Any]:
    """Read a bounded, prompt-safe evidence summary for one workspace file."""

    relative_path = normalize_workspace_relative_path(path)
    if not user_id or not session_id or not relative_path:
        return {
            "status": "error",
            "error": "invalid_path",
            "path": path,
        }

    objects = list_session_objects(user_id, session_id)
    matched_key = ""
    matched_meta = None
    for storage_key, meta in objects.items():
        if strip_session_prefix(storage_key, user_id, session_id) == relative_path:
            matched_key = storage_key
            matched_meta = meta
            break

    if matched_meta is None:
        available = [
            strip_session_prefix(key, user_id, session_id)
            for key in sorted(objects.keys())
        ][:20]
        return {
            "status": "not_found",
            "path": relative_path,
            "available_files": available,
        }

    suffix = _extension_for_path(relative_path)
    try:
        data = _read_object_bytes(
            matched_key,
            matched_meta.size_bytes,
            max_bytes=max_bytes,
        )
    except Exception as exc:
        return {
            "status": "error",
            "error": type(exc).__name__,
            "message": str(exc),
            "path": relative_path,
            "size_bytes": matched_meta.size_bytes,
        }

    truncated = matched_meta.size_bytes > len(data)
    sha256 = hashlib.sha256(data).hexdigest()
    text, encoding, had_decode_errors = _decode_text(data)
    is_likely_text = suffix in _TEXT_EXTENSIONS or not had_decode_errors
    evidence: dict[str, Any] = {
        "status": "ok",
        "path": relative_path,
        "file_name": relative_path.rsplit("/", 1)[-1],
        "type": classify_artifact(relative_path).get("type") if classify_artifact(relative_path) else None,
        "size_bytes": matched_meta.size_bytes,
        "read_bytes": len(data),
        "truncated": truncated,
        "content_type": matched_meta.content_type,
        "sha256_read_prefix": sha256,
        "encoding": encoding if is_likely_text else None,
    }

    if not is_likely_text:
        evidence["content_kind"] = "binary_or_unknown"
        return evidence

    fasta_summary = None
    if suffix in _FASTA_EXTENSIONS or text.lstrip().startswith(">"):
        fasta_summary = _parse_fasta_summary(text, truncated=truncated)
    elif _looks_like_plain_sequence_text(text):
        fasta_summary = _parse_fasta_summary(text, truncated=truncated)

    if fasta_summary:
        evidence["content_kind"] = "sequence"
        evidence["sequence_summary"] = fasta_summary
        return evidence

    json_summary = _summarize_json_text(text)
    if json_summary is not None:
        evidence["content_kind"] = "json"
        evidence["json_summary"] = json_summary
        return evidence

    table_summary = _summarize_table_text(text, suffix=suffix)
    if table_summary is not None:
        evidence["content_kind"] = table_summary["format"]
        evidence["table_summary"] = table_summary
        return evidence

    evidence["content_kind"] = "text"
    evidence["text_preview"] = _truncate_text(text, _MAX_TEXT_PREVIEW_CHARS)
    return evidence


async def collect_artifact_evidence(
    user_id: str,
    session_id: str,
    artifact_inventory: list[dict[str, Any]],
    *,
    max_files: int = _MAX_EVIDENCE_FILES,
) -> dict[str, Any]:
    """Collect compact evidence summaries for user-provided workspace inputs."""

    if not user_id or not session_id or not artifact_inventory:
        return {}

    candidates = [
        item
        for item in artifact_inventory
        if item.get("path") and artifact_is_verified_user_upload(item)
    ][:max_files]
    if not candidates:
        return {}

    files = []
    for item in candidates:
        evidence = await asyncio.to_thread(
            inspect_workspace_file_evidence,
            user_id,
            session_id,
            item["path"],
        )
        # ``inspect_workspace_file_evidence`` is intentionally usable as a
        # standalone read helper and therefore cannot consult the inventory's
        # provenance marker.  Re-bind the public evidence type here only after
        # the candidate passed the DB-backed upload predicate above.
        if artifact_is_verified_user_upload(item) and isinstance(evidence, dict):
            evidence["type"] = "user_upload"
            evidence["source"] = "user"
            evidence["trust"] = "high"
            evidence["source_tool"] = "user_upload"
            evidence["provenance_verified"] = True
            evidence["ownership_verified"] = True
        # File summaries are passed to the contextual assessor as factual
        # evidence. Do not attach a keyword-derived risk label: the complete
        # target, operation, and purpose are assessed semantically upstream.
        files.append(evidence)

    return {
        "source": "workspace_user_uploads",
        "files": files,
        "planner_guidance": (
            "These summaries are read-only evidence extracted from uploaded files. "
            "Use them before asking the user to paste or confirm file content."
        ),
    }


async def load_input_inventory_snapshot(
    user_id: str,
    session_id: str,
    *,
    max_bytes: int = 128 * 1024 * 1024,
) -> dict[str, Any] | None:
    """Load the current session input_inventory.json if present."""

    if not user_id or not session_id:
        return None

    objects = list_session_objects(user_id, session_id)
    candidates = []
    for storage_key, meta in objects.items():
        relative_path = strip_session_prefix(storage_key, user_id, session_id)
        if relative_path == "input_inventory.json" or relative_path.endswith(
            "/input_inventory.json"
        ):
            candidates.append((storage_key, meta))
    if not candidates:
        return None

    storage_key, meta = sorted(candidates, key=lambda item: item[0])[-1]
    try:
        # This is a typed authority artifact, not a prompt preview. A partial
        # JSON prefix cannot support provenance or complete source coverage.
        if meta.size_bytes > max_bytes:
            raise ValueError("input_inventory_exceeds_read_limit")
        def read_snapshot_bytes() -> bytes:
            response = get_r2_client().get_object(Bucket=settings.R2_GLOBAL_BUCKET, Key=storage_key)
            body = response["Body"]
            try:
                data = body.read(max_bytes + 1)
            finally:
                close = getattr(body, "close", None)
                if callable(close):
                    close()
            if len(data) > max_bytes:
                raise ValueError("input_inventory_exceeds_read_limit")
            return data
        data = await asyncio.to_thread(read_snapshot_bytes)
        payload = json.loads(data.decode("utf-8"))
        if not isinstance(payload, dict):
            return {
                "status": "error",
                "path": strip_session_prefix(storage_key, user_id, session_id),
                "error": "input_inventory_root_must_be_object",
            }
        return {
            **payload,
            "_snapshot": {
                "path": strip_session_prefix(storage_key, user_id, session_id),
                "sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
                "size_bytes": len(data),
            },
        }
    except Exception as exc:
        return {
            "status": "error",
            "path": strip_session_prefix(storage_key, user_id, session_id),
            "error": str(exc),
        }


def _extract_recent_turns(
    messages,
    latest_user_input: str = "",
    max_user_turns: int = 3,
    max_ai_turns: int = 2,
) -> tuple[list[str], list[str]]:
    recent_user_turns: list[str] = []
    recent_ai_turns: list[str] = []

    for msg in reversed(messages or []):
        if isinstance(msg, HumanMessage):
            content = msg.content if hasattr(msg, "content") else str(msg)
            if content and content != latest_user_input:
                recent_user_turns.append(_truncate_text(str(content)))
            if len(recent_user_turns) >= max_user_turns:
                break
    recent_user_turns.reverse()

    for msg in reversed(messages or []):
        if isinstance(msg, AIMessage):
            content = msg.content if hasattr(msg, "content") else str(msg)
            if isinstance(content, str) and content.strip():
                recent_ai_turns.append(_truncate_text(content))
            if len(recent_ai_turns) >= max_ai_turns:
                break
    recent_ai_turns.reverse()

    return recent_user_turns, recent_ai_turns


def summarize_todo_state(
    todos: list[dict[str, Any]] | None,
    current_todo: str | None,
) -> dict[str, Any]:
    todo_list = list(todos or [])
    if not todo_list:
        return {
            "total": 0,
            "counts": {},
            "current_todo": None,
            "next_pending_todo": None,
            "has_active_todo": False,
        }

    counts = Counter((todo.get("status") or "pending") for todo in todo_list)
    current = next((todo for todo in todo_list if todo.get("id") == current_todo), None)
    next_pending = next(
        (todo for todo in todo_list if todo.get("status") in {"pending", "running", "planned"}),
        None,
    )

    def _todo_summary(todo: dict[str, Any] | None) -> dict[str, Any] | None:
        if not todo:
            return None
        return {
            "id": todo.get("id"),
            "name": todo.get("name") or todo.get("description", "")[:80],
            "status": todo.get("status"),
            "skills": todo.get("skills") or [],
        }

    return {
        "total": len(todo_list),
        "counts": dict(counts),
        "current_todo": _todo_summary(current),
        "next_pending_todo": _todo_summary(next_pending),
        "has_active_todo": (
            counts.get("running", 0) > 0
            or counts.get("pending", 0) > 0
            or counts.get("planned", 0) > 0
        ),
    }


_GENE_ASSEMBLY_WORKFLOW = "gene-assembly-workflow"
_GENE_ASSEMBLY_CONTINUATION_SCHEMA = "gene_assembly.continuation.v1"
_GENE_ASSEMBLY_PHASE_STATUSES = {
    "planned",
    "pending",
    "running",
    "done",
    "failed",
    "cancelled",
    "superseded",
}
_GENE_ASSEMBLY_MODES = {"gene_only_pca", "vector_cloning"}
_GENE_ASSEMBLY_WORKFLOW_SCOPES = {
    "assembly_only",
    "vector_frame_only",
    "full_alphatool",
    "optimize_only",
}
_CONTINUATION_CLARIFICATION_SOURCE_ID_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
)


def gene_assembly_clarification_source_question_id(
    source: Any,
    *,
    prefix: Any,
) -> str | None:
    """Return the validated question id carried by a clarification source."""

    source_text = str(source or "").strip()
    prefix_text = str(prefix or "")
    if not prefix_text or not source_text.startswith(prefix_text):
        return None
    question_id = source_text[len(prefix_text) :].strip()
    if _CONTINUATION_CLARIFICATION_SOURCE_ID_RE.fullmatch(question_id) is None:
        return None
    return question_id


def _gene_assembly_semantic_dimensions() -> dict[str, dict[str, Any]]:
    """Return the installed semantic-source declarations for continuation."""

    try:
        manifest = load_gene_assembly_phase_contract()
    except Exception:
        return {}
    planner_binding = manifest.get("planner_binding")
    semantic = (
        planner_binding.get("semantic_context")
        if isinstance(planner_binding, dict)
        else None
    )
    dimensions = semantic.get("semantic_dimensions") if isinstance(semantic, dict) else None
    return {
        str(key): dict(value)
        for key, value in (dimensions.items() if isinstance(dimensions, dict) else [])
        if isinstance(value, dict)
    }


def _continuation_semantic_source_is_valid(
    dimension_id: str,
    *,
    value: Any,
    source: Any,
) -> bool:
    """Validate a persisted source without requiring the prior Run's live receipt."""

    dimension = _gene_assembly_semantic_dimensions().get(dimension_id) or {}
    source_text = str(source or "").strip()
    if not dimension or value not in set(dimension.get("allowed_values") or []):
        return False
    if source_text in set(dimension.get("source_exact_values") or []):
        default = dimension.get("default")
        if (
            isinstance(default, dict)
            and source_text == str(default.get("source") or "")
        ):
            return value == default.get("value")
        return True
    prefix = str(dimension.get("source_clarification_prefix") or "")
    return (
        gene_assembly_clarification_source_question_id(
            source_text,
            prefix=prefix,
        )
        is not None
    )


def _bounded_runtime_scalar(value: Any, *, limit: int = 160) -> str | None:
    """Return one prompt-safe scalar; never serialize arbitrary event objects."""

    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:limit]


def project_gene_assembly_continuation(
    todo_event_payloads: list[dict[str, Any]],
    *,
    source_run_id: str,
    source_run_status: str | None,
) -> dict[str, Any] | None:
    """Project prior-run Todo events into a small continuation-only snapshot.

    The event log may contain descriptions, tool inputs and scientific payloads.
    None of those belong in a fresh run.  Only canonical routing identity,
    phase status and an explicitly reviewed host cross the run boundary.
    """

    projected: list[dict[str, Any]] = []
    for event_order, payload in enumerate(todo_event_payloads or []):
        if not isinstance(payload, dict):
            continue
        raw_todo = payload.get("todo")
        todo = raw_todo if isinstance(raw_todo, dict) else payload
        context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
        workflow = _bounded_runtime_scalar(
            todo.get("workflow") or context.get("workflow")
        )
        if workflow != _GENE_ASSEMBLY_WORKFLOW:
            continue

        phase_id = _bounded_runtime_scalar(
            todo.get("phase_id") or context.get("phase_id")
        )
        stage_skill = _bounded_runtime_scalar(
            todo.get("stage_skill") or context.get("stage_skill")
        )
        try:
            phase_index = int(todo.get("phase_index") or context.get("phase_index"))
        except (TypeError, ValueError):
            phase_index = 0
        try:
            phase_total = int(todo.get("phase_total") or context.get("phase_total"))
        except (TypeError, ValueError):
            phase_total = 0
        if phase_total < phase_index:
            phase_total = 0
        if not phase_id or not stage_skill or phase_index < 1:
            # Malformed LLM Todos are not continuation authority.
            continue

        status = _bounded_runtime_scalar(
            todo.get("phase_status") or todo.get("status") or "planned"
        )
        if status not in _GENE_ASSEMBLY_PHASE_STATUSES:
            status = "planned"

        targets: list[str] = []
        for value in (
            todo.get("requested_target"),
            todo.get("target"),
            context.get("requested_target"),
            context.get("requested_variant"),
            context.get("target"),
        ):
            target = _bounded_runtime_scalar(value)
            if target and target not in targets:
                targets.append(target)
        for source in (todo.get("targets"), context.get("targets")):
            if not isinstance(source, list):
                continue
            for value in source[:20]:
                target = _bounded_runtime_scalar(value)
                if target and target not in targets:
                    targets.append(target)

        mode = _bounded_runtime_scalar(
            todo.get("assembly_mode")
            or context.get("assembly_mode")
            or (
                context.get("construct_intent", {}).get("mode")
                if isinstance(context.get("construct_intent"), dict)
                else None
            )
        )
        if mode not in _GENE_ASSEMBLY_MODES:
            mode = None
        mode_source = _bounded_runtime_scalar(
            todo.get("assembly_mode_source")
            or context.get("assembly_mode_source")
        )
        construct_type = _bounded_runtime_scalar(
            todo.get("construct_type") or context.get("construct_type")
        )
        construct_dimension = _gene_assembly_semantic_dimensions().get(
            "construct_type"
        ) or {}
        construct_type_valid = construct_type is None or construct_type in set(
            construct_dimension.get("allowed_values") or []
        )

        workflow_scope = _bounded_runtime_scalar(
            todo.get("workflow_scope")
            or context.get("workflow_scope")
            or (
                context.get("construct_intent", {}).get("workflow_scope")
                if isinstance(context.get("construct_intent"), dict)
                else None
            )
        )
        if workflow_scope not in _GENE_ASSEMBLY_WORKFLOW_SCOPES:
            workflow_scope = None
        workflow_scope_source = _bounded_runtime_scalar(
            todo.get("workflow_scope_source")
            or context.get("workflow_scope_source")
            or context.get("construct_intent_source")
        )

        confirmed_host = None
        host_confirmation = context.get("expression_host_confirmation")
        if (
            isinstance(host_confirmation, dict)
            and host_confirmation.get("source") == "explicit_host_review"
        ):
            confirmed_host = _bounded_runtime_scalar(
                context.get("confirmed_expression_host")
            )

        projected.append(
            {
                "event_order": event_order,
                "todo_id": _bounded_runtime_scalar(todo.get("id")),
                "workflow_instance_id": _bounded_runtime_scalar(
                    todo.get("workflow_instance_id")
                    or context.get("workflow_instance_id")
                ),
                "phase_id": phase_id,
                "phase_index": phase_index,
                "phase_total": phase_total or None,
                "status": status,
                "stage_skill": stage_skill,
                "targets": targets,
                "assembly_mode": mode,
                "assembly_mode_source": mode_source,
                "assembly_mode_source_valid": (
                    _continuation_semantic_source_is_valid(
                        "assembly_mode",
                        value=mode,
                        source=mode_source,
                    )
                    if mode is not None and mode_source is not None
                    else False
                ),
                "construct_type": construct_type,
                "construct_type_valid": construct_type_valid,
                "workflow_scope": workflow_scope,
                "workflow_scope_source": workflow_scope_source,
                "workflow_scope_source_valid": (
                    _continuation_semantic_source_is_valid(
                        "workflow_scope",
                        value=workflow_scope,
                        source=workflow_scope_source,
                    )
                    if workflow_scope is not None
                    and workflow_scope_source is not None
                    else False
                ),
                "target_vector": _bounded_runtime_scalar(
                    todo.get("target_vector") or context.get("target_vector")
                ),
                "confirmed_host": confirmed_host,
            }
        )

    if not projected:
        return None

    explicit_instances = [
        item["workflow_instance_id"]
        for item in projected
        if item.get("workflow_instance_id")
    ]
    workflow_instance_id = (
        explicit_instances[-1]
        if explicit_instances
        else f"gene-assembly:{source_run_id}"
    )
    scoped = [
        item
        for item in projected
        if (
            item.get("workflow_instance_id") == workflow_instance_id
            if explicit_instances
            else not item.get("workflow_instance_id")
        )
    ]

    # todo_upsert is append-only.  The last event for a phase is authoritative.
    latest_by_phase: dict[str, dict[str, Any]] = {}
    for item in scoped:
        latest_by_phase[item["phase_id"]] = item
    phases = sorted(
        latest_by_phase.values(),
        key=lambda item: (item["phase_index"], item["event_order"]),
    )
    if not phases:
        return None

    targets: list[str] = []
    modes: list[str] = []
    mode_sources: list[str] = []
    construct_types: list[str] = []
    workflow_scopes: list[str] = []
    workflow_scope_sources: list[str] = []
    vectors: list[str] = []
    confirmed_host = None
    for item in phases:
        for target in item["targets"]:
            if target not in targets:
                targets.append(target)
        if item.get("assembly_mode") and item["assembly_mode"] not in modes:
            modes.append(item["assembly_mode"])
        if (
            item.get("assembly_mode_source")
            and item["assembly_mode_source"] not in mode_sources
        ):
            mode_sources.append(item["assembly_mode_source"])
        if (
            item.get("construct_type")
            and item["construct_type"] not in construct_types
        ):
            construct_types.append(item["construct_type"])
        if (
            item.get("workflow_scope")
            and item["workflow_scope"] not in workflow_scopes
        ):
            workflow_scopes.append(item["workflow_scope"])
        if (
            item.get("workflow_scope_source")
            and item["workflow_scope_source"] not in workflow_scope_sources
        ):
            workflow_scope_sources.append(item["workflow_scope_source"])
        if item.get("target_vector") and item["target_vector"] not in vectors:
            vectors.append(item["target_vector"])
        if item.get("confirmed_host"):
            confirmed_host = item["confirmed_host"]

    blockers: list[str] = []
    if not targets:
        blockers.append("requested_target_missing")
    if len(modes) != 1:
        blockers.append("assembly_mode_missing" if not modes else "assembly_mode_conflict")
    if any(item.get("assembly_mode") and not item.get("assembly_mode_source") for item in phases):
        blockers.append("assembly_mode_source_missing")
    if len(mode_sources) > 1:
        blockers.append("assembly_mode_source_conflict")
    if any(
        item.get("assembly_mode")
        and item.get("assembly_mode_source")
        and item.get("assembly_mode_source_valid") is not True
        for item in phases
    ):
        blockers.append("assembly_mode_source_invalid")
    if len(workflow_scopes) != 1:
        blockers.append(
            "workflow_scope_missing"
            if not workflow_scopes
            else "workflow_scope_conflict"
        )
    if not workflow_scope_sources or any(
        item.get("workflow_scope") and not item.get("workflow_scope_source")
        for item in phases
    ):
        blockers.append("workflow_scope_source_missing")
    if len(workflow_scope_sources) > 1:
        blockers.append("workflow_scope_source_conflict")
    if any(
        item.get("workflow_scope")
        and item.get("workflow_scope_source")
        and item.get("workflow_scope_source_valid") is not True
        for item in phases
    ):
        blockers.append("workflow_scope_source_invalid")
    if len(construct_types) > 1:
        blockers.append("construct_type_conflict")
    if any(item.get("construct_type_valid") is not True for item in phases):
        blockers.append("construct_type_invalid")
    if len(vectors) > 1:
        blockers.append("target_vector_conflict")
    phase_totals = {
        int(item["phase_total"])
        for item in phases
        if isinstance(item.get("phase_total"), int) and item["phase_total"] > 0
    }
    if len(phase_totals) > 1:
        blockers.append("phase_total_conflict")
    workflow_phase_total = (
        next(iter(phase_totals))
        if len(phase_totals) == 1
        else max((item["phase_index"] for item in phases), default=0) or None
    )

    phase_statuses = [
        {
            "phase_id": item["phase_id"],
            "phase_index": item["phase_index"],
            "phase_total": item.get("phase_total") or workflow_phase_total,
            "status": item["status"],
            "stage_skill": item["stage_skill"],
        }
        for item in phases
    ]
    next_phase = next(
        (item["phase_id"] for item in phase_statuses if item["status"] != "done"),
        None,
    )
    workflow_scope = workflow_scopes[0] if len(workflow_scopes) == 1 else None
    workflow_scope_source = (
        workflow_scope_sources[0] if len(workflow_scope_sources) == 1 else None
    )

    return {
        "schema_version": _GENE_ASSEMBLY_CONTINUATION_SCHEMA,
        "source_run_id": str(source_run_id),
        "source_run_status": _bounded_runtime_scalar(source_run_status),
        "workflow_name": _GENE_ASSEMBLY_WORKFLOW,
        "workflow_instance_id": workflow_instance_id,
        "requested_target": targets[0] if targets else None,
        "requested_targets": targets[:20],
        "assembly_mode": modes[0] if len(modes) == 1 else None,
        "assembly_mode_source": (
            mode_sources[0] if len(mode_sources) == 1 else None
        ),
        "construct_type": (
            construct_types[0] if len(construct_types) == 1 else None
        ),
        "workflow_scope": workflow_scope,
        "workflow_scope_source": workflow_scope_source,
        "target_vector": vectors[0] if len(vectors) == 1 else None,
        "confirmed_host": confirmed_host,
        "workflow_phase_total": workflow_phase_total,
        "phase_statuses": phase_statuses,
        "next_phase_id": next_phase,
        "projection_blockers": blockers,
    }


async def load_session_runtime_snapshot(
    user_id: str,
    session_id: str,
    current_run_id: str | None = None,
) -> dict[str, Any]:
    """Load lightweight session/runtime metadata shared by router and planner."""

    if not user_id or not session_id:
        return {}

    try:
        user_uuid = UUID(str(user_id))
        session_uuid = UUID(str(session_id))
    except (TypeError, ValueError):
        return {}

    current_run_uuid: UUID | None = None
    if current_run_id:
        try:
            current_run_uuid = UUID(str(current_run_id))
        except (TypeError, ValueError):
            current_run_uuid = None

    interrupt_summary: dict[str, Any] | None = None
    canonical_gene_assembly_continuation: dict[str, Any] | None = None

    async with async_session() as session:
        session_stmt = select(Session).where(
            Session.id == session_uuid,
            Session.user_id == user_uuid,
            Session.is_deleted == false(),
        )
        session_row = (await session.execute(session_stmt)).scalars().first()

        run_stmt = select(Run).where(
            Run.session_id == session_uuid,
            Run.user_id == user_uuid,
            Run.is_deleted == false(),
        )
        if current_run_uuid is not None:
            run_stmt = run_stmt.where(Run.id != current_run_uuid)
        run_stmt = run_stmt.order_by(Run.created_at.desc()).limit(5)
        run_rows = list((await session.execute(run_stmt)).scalars().all())

        # A fresh run may continue only the immediately preceding Run's
        # canonical workflow projection.  Never scan farther back: doing so
        # would revive a stale target after an unrelated/new-target turn.
        if run_rows:
            prior_run = run_rows[0]
            todo_event_stmt = (
                select(RunEvent)
                .where(
                    RunEvent.run_id == prior_run.id,
                    RunEvent.event_type == "todo_upsert",
                )
                .order_by(RunEvent.seq.asc())
            )
            todo_event_rows = list(
                (await session.execute(todo_event_stmt)).scalars().all()
            )
            canonical_gene_assembly_continuation = (
                project_gene_assembly_continuation(
                    [dict(event.payload or {}) for event in todo_event_rows],
                    source_run_id=str(prior_run.id),
                    source_run_status=str(prior_run.status or ""),
                )
            )

        interrupt_run_ids = [run.id for run in run_rows if run.status == "interrupt_waiting"]
        if interrupt_run_ids:
            interrupt_stmt = (
                select(RunEvent)
                .where(
                    RunEvent.run_id.in_(interrupt_run_ids),
                    RunEvent.event_type == "interrupt",
                )
                .order_by(desc(RunEvent.created_at), desc(RunEvent.seq))
                .limit(1)
            )
            interrupt_event = (await session.execute(interrupt_stmt)).scalars().first()
            if interrupt_event is not None:
                payload = dict(interrupt_event.payload or {})
                current_plan = list(payload.get("current_plan") or [])
                active_phase = None
                for todo in current_plan:
                    if todo.get("phase_id") and todo.get("status") in {"running", "pending"}:
                        active_phase = todo.get("phase_id")
                        break
                interrupt_summary = {
                    "run_id": str(interrupt_event.run_id),
                    "interrupt_type": payload.get("interrupt_type"),
                    "review_type": payload.get("review_type"),
                    "active_phase": active_phase,
                    "plan_size": len(current_plan),
                }

    recent_runs = [
        {
            "run_id": str(run.id),
            "status": run.status,
            "created_at": run.created_at.isoformat() if run.created_at else None,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "ended_at": run.ended_at.isoformat() if run.ended_at else None,
        }
        for run in run_rows
    ]

    return {
        "session_status": session_row.status if session_row else None,
        "last_run_status": recent_runs[0]["status"] if recent_runs else None,
        "latest_active_run": recent_runs[0] if recent_runs else None,
        "has_interrupt_waiting": any(
            run["status"] == "interrupt_waiting" for run in recent_runs
        ),
        "has_running_run": any(run["status"] == "running" for run in recent_runs),
        "interrupt_summary": interrupt_summary,
        "recent_runs": recent_runs[:3],
        "canonical_gene_assembly_continuation": (
            canonical_gene_assembly_continuation
        ),
    }


def build_session_work_context(
    *,
    latest_user_input: str,
    messages,
    artifact_inventory: list[dict[str, str]],
    artifact_evidence: dict[str, Any] | None = None,
    todos: list[dict[str, Any]] | None = None,
    current_todo: str | None = None,
    clarification: dict[str, Any] | None = None,
    clarification_resolutions: list[dict[str, Any]] | None = None,
    runtime_snapshot: dict[str, Any] | None = None,
    workflow_name: str | None = None,
    active_phase: str | None = None,
    phase_plan: list[dict[str, Any]] | None = None,
    routing_mode: str | None = None,
    routing_plan_action: str | None = None,
    biosafety: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a shared context bundle for router/planner decisions."""

    entry_hints, constraints = build_entry_hints(artifact_inventory)
    phase_hints = build_phase_hints(artifact_inventory)
    phase_summary = summarize_phase_hints(phase_hints)
    recent_user_turns, recent_ai_turns = _extract_recent_turns(
        messages, latest_user_input=latest_user_input
    )
    workflow_stage = infer_workflow_stage(artifact_inventory)
    runtime_snapshot = runtime_snapshot or {}
    continuation = runtime_snapshot.get("canonical_gene_assembly_continuation")
    if not isinstance(continuation, dict):
        continuation = {}
    continuation_phases = continuation.get("phase_statuses")
    if not isinstance(continuation_phases, list):
        continuation_phases = []
    resolved_workflow_name = (
        workflow_name
        or phase_summary["workflow_name"]
        or continuation.get("workflow_name")
    )
    resolved_phase_plan = list(phase_plan or continuation_phases)
    resolved_active_phase = active_phase or continuation.get("next_phase_id")

    return {
        "current_request": latest_user_input,
        "current_stage": workflow_stage,
        "workflow_stage": workflow_stage,
        "workflow_name": resolved_workflow_name,
        "active_phase": resolved_active_phase,
        "phase_plan": resolved_phase_plan,
        "recent_user_turns": recent_user_turns,
        "recent_ai_turns": recent_ai_turns,
        "artifact_inventory": artifact_inventory,
        "artifact_evidence": artifact_evidence or {},
        "recommended_entries": entry_hints,
        "phase_hints": phase_hints,
        "phase_hint": phase_summary["phase_hint"],
        "remaining_phases": phase_summary["remaining_phases"],
        "constraints": constraints,
        "todo_state": summarize_todo_state(todos, current_todo),
        "clarification_pending": bool(clarification),
        "clarification_resolutions": list(clarification_resolutions or []),
        "routing_mode": routing_mode,
        "plan_action_hint": routing_plan_action,
        "runtime_snapshot": runtime_snapshot,
        "biosafety": biosafety or {},
    }


def render_session_work_context(session_work_context: dict[str, Any]) -> str:
    """Render the shared context bundle as prompt-safe XML-ish text."""

    if not session_work_context:
        return "<session_work_context></session_work_context>"

    lines = [
        "<session_work_context>",
        json.dumps(session_work_context, ensure_ascii=False, indent=2),
        "</session_work_context>",
    ]
    return "\n".join(lines)


def _artifact_json_metadata(
    artifact_type: str,
    payload: Any,
) -> dict[str, Any]:
    """Return only contract identity fields used by deterministic routing.

    The complete file remains the source of truth.  This projection exists so
    planner and tool guards can bind one current object without exposing an
    arbitrary JSON document as trusted metadata.
    """

    if not isinstance(payload, dict):
        return {}

    common_fields = (
        "schema_version",
        "workflow_id",
        "workflow_type",
        "bundle_id",
        "stage",
        "kind",
        "frozen",
        "status",
        "reviewer_run_id",
        "reviewed_bundle_id",
        "reviewed_bundle_sha256",
        "approved_bundle_id",
        "approved_bundle_sha256",
        "decision",
        "protocol_parameter_manifest_sha256",
        "manual_sop_sha256",
        "hardware_binding_sha256",
        "protocol_action_manifest_sha256",
        "device_sop_sha256",
        "confirmation_ref",
        "confirmation_event_id",
        "confirmation_run_id",
        "source_review_run_id",
        "confirmed_by_user_id",
        "profile_id",
        "scope",
    )
    metadata = {
        field: payload[field]
        for field in common_fields
        if field in payload
        and isinstance(payload[field], (str, int, float, bool, type(None)))
    }
    return metadata


def _read_inventory_contract_identity(
    storage_key: str,
    size_bytes: int,
    artifact_type: str,
) -> dict[str, Any]:
    """Hash one current object and project its strict contract identity."""

    if size_bytes < 0 or size_bytes > 10_000_000:
        return {"contract_read_error": "artifact_size_out_of_bounds"}
    try:
        content = _read_object_bytes(
            storage_key,
            size_bytes,
            max_bytes=max(1, size_bytes),
        )
        if len(content) != size_bytes:
            raise ValueError("artifact read was truncated")
    except Exception:
        return {"contract_read_error": "artifact_unreadable"}

    result: dict[str, Any] = {
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
        "size_bytes": size_bytes,
    }
    if storage_key.lower().endswith(".json"):
        try:
            payload = json.loads(content.decode("utf-8-sig"))
        except Exception:
            result["contract_read_error"] = "invalid_json"
        else:
            result["metadata"] = _artifact_json_metadata(artifact_type, payload)
            try:
                if artifact_type == "hardware_binding":
                    AlphaToolHardwareBindingV2.model_validate(payload)
                    result["contract_validated"] = True
                elif artifact_type == "protocol_action_draft":
                    ProtocolActionDraftV2.model_validate(payload)
                    result["contract_validated"] = True
                elif artifact_type == "automation_confirmation_receipt":
                    validate_confirmation_receipt(payload)
                    result["confirmation_artifacts"] = payload["artifacts"]
                    result["contract_validated"] = True
            except Exception:
                result["contract_validated"] = False
    return result


def _artifact_relative_path(value: Any) -> str:
    return normalize_workspace_relative_path(str(value or ""))


async def _annotate_code_design_review_provenance(
    *,
    user_id: str,
    session_id: str,
    artifact_inventory: list[dict[str, Any]],
) -> None:
    """Mark only DB-verified reviewer bundle/receipt pairs as trusted.

    A root filename, a JSON field claiming approval, or a system-written object
    is insufficient.  The current bytes must equal the exact input/output refs
    of a completed independent reviewer Run owned by this user and session.
    """

    try:
        user_uuid = UUID(str(user_id))
        session_uuid = UUID(str(session_id))
    except (TypeError, ValueError):
        return

    by_path = {
        str(item.get("path") or ""): item
        for item in artifact_inventory
        if item.get("path")
    }
    if not by_path:
        return

    async with async_session() as db:
        stmt = (
            select(Run)
            .where(
                Run.session_id == session_uuid,
                Run.user_id == user_uuid,
                Run.status == "completed",
                Run.code_design_run_kind == CodeDesignRunKind.REVIEW.value,
                Run.is_deleted == false(),
            )
            .order_by(Run.created_at.asc())
        )
        reviewer_runs = list((await db.execute(stmt)).scalars().all())

    for reviewer_run in reviewer_runs:
        reviewer_run_id = str(reviewer_run.id)
        try:
            manifest = StageInputManifest.model_validate(
                reviewer_run.code_design_input_manifest
            )
            output_bundle = ArtifactBundle.model_validate(
                reviewer_run.code_design_output_bundle
            )
        except Exception:
            continue

        if (
            manifest.workflow_id != reviewer_run.code_design_workflow_id
            or manifest.stage.value != reviewer_run.code_design_stage
            or manifest.run_kind != CodeDesignRunKind.REVIEW
            or output_bundle.workflow_id != manifest.workflow_id
            or output_bundle.stage != manifest.stage
            or output_bundle.kind != CodeDesignBundleKind.REVIEW_OUTPUT
            or output_bundle.producer_run_id != reviewer_run_id
        ):
            continue

        bundle_refs = [
            artifact
            for artifact in manifest.allowed_artifacts
            if artifact.role == CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST
        ]
        receipt_refs = [
            artifact
            for artifact in output_bundle.artifacts
            if artifact.role == CodeDesignArtifactRole.REVIEW_RESULT
        ]
        if len(bundle_refs) != 1 or len(receipt_refs) != 1:
            continue
        bundle_ref = bundle_refs[0]
        receipt_ref = receipt_refs[0]
        bundle_path = _artifact_relative_path(bundle_ref.path)
        receipt_path = _artifact_relative_path(receipt_ref.path)
        bundle_item = by_path.get(bundle_path)
        receipt_item = by_path.get(receipt_path)
        if not bundle_item or not receipt_item:
            continue
        if (
            bundle_item.get("sha256") != bundle_ref.sha256
            or receipt_item.get("sha256") != receipt_ref.sha256
            or bundle_item.get("size_bytes") != bundle_ref.size_bytes
            or receipt_item.get("size_bytes") != receipt_ref.size_bytes
            or receipt_ref.producer_run_id != reviewer_run_id
        ):
            continue

        bundle_meta = dict(bundle_ref.metadata or {})
        receipt_meta = dict(receipt_ref.metadata or {})
        try:
            review = ReviewResult.model_validate(
                {
                    key: value
                    for key, value in receipt_meta.items()
                    if key != "workflow_type"
                }
            )
        except Exception:
            continue
        if (
            bundle_meta.get("schema_version")
            != "code_design.artifact_bundle.v1"
            or bundle_meta.get("workflow_id") != manifest.workflow_id
            or bundle_meta.get("bundle_id") != manifest.upstream_bundle_id
            or bundle_meta.get("stage") != manifest.stage.value
            or bundle_meta.get("kind") != CodeDesignBundleKind.STAGE_OUTPUT.value
            or bundle_meta.get("frozen") is not True
            or output_bundle.parent_bundle_id != manifest.upstream_bundle_id
            or review.workflow_id != manifest.workflow_id
            or review.reviewer_run_id != reviewer_run_id
            or review.decision.value != "approved"
            or review.reviewed_bundle_id != manifest.upstream_bundle_id
            or review.approved_bundle_id != manifest.upstream_bundle_id
            or review.reviewed_bundle_sha256 != bundle_ref.sha256
            or review.approved_bundle_sha256 != bundle_ref.sha256
        ):
            continue

        for item, artifact_ref in (
            (bundle_item, bundle_ref),
            (receipt_item, receipt_ref),
        ):
            item["source"] = "system"
            item["trust"] = "high"
            item["provenance_verified"] = True
            item["reviewer_run_id"] = reviewer_run_id
            item["code_design_artifact_ref"] = artifact_ref.model_dump(mode="json")
        bundle_item["review_input_artifacts"] = [
            artifact.model_dump(mode="json")
            for artifact in manifest.allowed_artifacts
        ]


def _exact_artifact_role(
    artifacts: list[Any],
    role: CodeDesignArtifactRole,
) -> Any | None:
    matches = [artifact for artifact in artifacts if artifact.role == role]
    return matches[0] if len(matches) == 1 else None


async def _annotate_authenticated_automation_confirmations(
    *,
    user_id: str,
    session_id: str,
    artifact_inventory: list[dict[str, Any]],
) -> None:
    """Authenticate Stage 2 hardware/action inputs against one persisted event.

    Contract-valid JSON is not confirmation authority.  Both current files must
    be outputs of a completed server-owned confirmation Run, bind the exact
    reviewed Stage 1 inputs, and match an append-only authenticated event.
    """

    try:
        user_uuid = UUID(str(user_id))
        session_uuid = UUID(str(session_id))
    except (TypeError, ValueError):
        return

    by_path = {
        str(item.get("path") or ""): item
        for item in artifact_inventory
        if item.get("path")
    }
    if not by_path:
        return

    async with async_session() as db:
        stmt = (
            select(Run, RunEvent)
            .join(RunEvent, RunEvent.run_id == Run.id)
            .where(
                Run.session_id == session_uuid,
                Run.user_id == user_uuid,
                Run.status == "completed",
                Run.code_design_run_kind == CodeDesignRunKind.REVIEW.value,
                RunEvent.event_type == "automation_hardware_action_confirmation",
                Run.is_deleted == false(),
            )
            .order_by(Run.created_at.asc())
        )
        confirmation_rows = list((await db.execute(stmt)).all())

    for confirmation_run, event in confirmation_rows:
        run_id = str(confirmation_run.id)
        try:
            manifest = StageInputManifest.model_validate(
                confirmation_run.code_design_input_manifest
            )
            output = ArtifactBundle.model_validate(
                confirmation_run.code_design_output_bundle
            )
        except Exception:
            continue

        if (
            manifest.workflow_id != confirmation_run.code_design_workflow_id
            or manifest.stage.value != confirmation_run.code_design_stage
            or manifest.run_kind != CodeDesignRunKind.REVIEW
            or output.workflow_id != manifest.workflow_id
            or output.stage != manifest.stage
            or output.kind != CodeDesignBundleKind.REVIEW_OUTPUT
            or output.producer_run_id != run_id
            or output.parent_bundle_id != manifest.upstream_bundle_id
            or confirmation_run.code_design_parent_run_id is None
            or not output.frozen
        ):
            continue

        source_bundle_ref = _exact_artifact_role(
            manifest.allowed_artifacts,
            CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST,
        )
        source_review_ref = _exact_artifact_role(
            manifest.allowed_artifacts,
            CodeDesignArtifactRole.REVIEW_RESULT,
        )
        parameter_ref = _exact_artifact_role(
            manifest.allowed_artifacts,
            CodeDesignArtifactRole.PROTOCOL_PARAMETER_MANIFEST,
        )
        manual_ref = _exact_artifact_role(
            manifest.allowed_artifacts,
            CodeDesignArtifactRole.MANUAL_SOP,
        )
        hardware_ref = _exact_artifact_role(
            output.artifacts,
            CodeDesignArtifactRole.HARDWARE_BINDING,
        )
        draft_ref = _exact_artifact_role(
            output.artifacts,
            CodeDesignArtifactRole.PROTOCOL_ACTION_DRAFT,
        )
        receipt_ref = _exact_artifact_role(
            output.artifacts,
            CodeDesignArtifactRole.OTHER,
        )
        refs = (
            source_bundle_ref,
            source_review_ref,
            parameter_ref,
            manual_ref,
            hardware_ref,
            draft_ref,
            receipt_ref,
        )
        if any(ref is None for ref in refs):
            continue

        current_items: list[dict[str, Any]] = []
        valid_current = True
        for ref in refs:
            item = by_path.get(_artifact_relative_path(ref.path))
            if (
                item is None
                or item.get("sha256") != ref.sha256
                or item.get("size_bytes") != ref.size_bytes
            ):
                valid_current = False
                break
            current_items.append(item)
        if not valid_current:
            continue
        (
            source_bundle_item,
            source_review_item,
            _parameter_item,
            _manual_item,
            hardware_item,
            draft_item,
            receipt_item,
        ) = current_items

        source_review_run_id = str(confirmation_run.code_design_parent_run_id)
        if (
            source_bundle_item.get("provenance_verified") is not True
            or source_review_item.get("provenance_verified") is not True
            or source_bundle_item.get("reviewer_run_id") != source_review_run_id
            or source_review_item.get("reviewer_run_id") != source_review_run_id
            or hardware_item.get("contract_validated") is not True
            or draft_item.get("contract_validated") is not True
            or receipt_item.get("contract_validated") is not True
        ):
            continue

        confirmation_ref = f"run-event:{event.id}"
        event_payload = event.payload if isinstance(event.payload, dict) else {}
        hardware_meta = dict(hardware_item.get("metadata") or {})
        draft_meta = dict(draft_item.get("metadata") or {})
        receipt_meta = dict(receipt_item.get("metadata") or {})
        receipt_artifacts = receipt_item.get("confirmation_artifacts")
        receipt_artifacts = (
            receipt_artifacts if isinstance(receipt_artifacts, dict) else {}
        )
        receipt_hardware = receipt_artifacts.get("hardware_binding")
        receipt_draft = receipt_artifacts.get("protocol_action_draft")
        if (
            event_payload.get("profile_id")
            != "alphatool_offline_teaching_pause_only_v1"
            or event_payload.get("scope") != "offline_simulation_only"
            or event_payload.get("workflow_id") != manifest.workflow_id
            or event_payload.get("source_review_run_id") != source_review_run_id
            or event_payload.get("confirmed_by_user_id") != str(user_uuid)
            or event_payload.get("confirmation_ref") != confirmation_ref
            or event_payload.get("hardware_binding_sha256") != hardware_ref.sha256
            or event_payload.get("protocol_action_draft_sha256") != draft_ref.sha256
            or hardware_meta.get("workflow_type") != "PCA_ASSEMBLY_V1"
            or hardware_meta.get("status") != "confirmed"
            or hardware_meta.get("confirmation_ref") != confirmation_ref
            or draft_meta.get("workflow_type") != "PCA_ASSEMBLY_V1"
            or draft_meta.get("status") != "confirmed"
            or draft_meta.get("confirmation_ref") != confirmation_ref
            or draft_meta.get("protocol_parameter_manifest_sha256")
            != parameter_ref.sha256
            or draft_meta.get("manual_sop_sha256") != manual_ref.sha256
            or draft_meta.get("hardware_binding_sha256") != hardware_ref.sha256
            or receipt_meta.get("confirmation_ref") != confirmation_ref
            or receipt_meta.get("confirmation_event_id") != str(event.id)
            or receipt_meta.get("confirmation_run_id") != run_id
            or receipt_meta.get("source_review_run_id") != source_review_run_id
            or receipt_meta.get("confirmed_by_user_id") != str(user_uuid)
            or not isinstance(receipt_hardware, dict)
            or receipt_hardware.get("path")
            != _artifact_relative_path(hardware_ref.path)
            or receipt_hardware.get("sha256") != hardware_ref.sha256
            or not isinstance(receipt_draft, dict)
            or receipt_draft.get("path") != _artifact_relative_path(draft_ref.path)
            or receipt_draft.get("sha256") != draft_ref.sha256
        ):
            continue

        for item, artifact_ref in (
            (hardware_item, hardware_ref),
            (draft_item, draft_ref),
            (receipt_item, receipt_ref),
        ):
            item["source"] = "system"
            item["trust"] = "high"
            item["confirmation_verified"] = True
            item["confirmation_run_id"] = run_id
            item["code_design_artifact_ref"] = artifact_ref.model_dump(mode="json")


async def collect_artifact_inventory(
    user_id: str,
    session_id: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Collect the stable artifact inventory for the current session."""

    if not user_id or not session_id:
        return {}, []

    objects = await asyncio.to_thread(list_session_objects, user_id, session_id)
    artifact_inventory: list[dict[str, Any]] = []

    upload_paths: dict[str, str] = {}
    for storage_key in sorted(objects.keys()):
        relative_path = strip_session_prefix(storage_key, user_id, session_id)
        if relative_path.startswith("uploads/"):
            upload_paths[storage_key] = relative_path
    upload_provenance = await load_current_user_upload_provenance(
        user_id,
        session_id,
        list(upload_paths),
    )

    candidates: list[dict[str, Any]] = []
    content_reads: list[tuple[int, Any]] = []
    upload_verifications: list[tuple[int, Any]] = []
    for storage_key in sorted(objects.keys()):
        relative_path = strip_session_prefix(storage_key, user_id, session_id)
        meta = objects[storage_key]
        artifact = classify_artifact(relative_path)
        if relative_path.startswith("uploads/"):
            artifact = _classify_upload_inventory_item(
                relative_path,
                storage_key=storage_key,
                object_size_bytes=int(meta.size_bytes),
                provenance=upload_provenance,
            )
        candidate = {
            "storage_key": storage_key,
            "relative_path": relative_path,
            "meta": meta,
            "artifact": artifact,
        }
        candidates.append(candidate)
        if (
            relative_path.startswith("uploads/")
            and isinstance(artifact, dict)
            and artifact.get("type") == "user_upload"
        ):
            upload_verifications.append(
                (
                    len(candidates) - 1,
                    asyncio.to_thread(
                        verify_persisted_user_upload_bytes,
                        storage_key,
                        relative_path=relative_path,
                        object_size_bytes=int(meta.size_bytes),
                        object_sha256=getattr(meta, "sha256", None),
                        artifact_row=(
                            upload_provenance.get(storage_key, {}).get("artifact")
                        ),
                    ),
                )
            )
        # A declared path is already bound to its installed Skill contract.
        # Inspect content only for otherwise-unclassified JSON artifacts, so
        # inventory collection does not add a second object-store read to every
        # normal artifact.
        if candidate["artifact"] is None:
            content_reads.append(
                (
                    len(candidates) - 1,
                    asyncio.to_thread(
                        _classify_artifact_content,
                        storage_key,
                        relative_path,
                        int(meta.size_bytes),
                    ),
                )
            )

    if content_reads:
        content_identities = await asyncio.gather(
            *(awaitable for _index, awaitable in content_reads)
        )
        for (index, _awaitable), content_identity in zip(
            content_reads, content_identities, strict=True
        ):
            candidates[index]["artifact"] = _merge_declared_artifact_identity(
                None,
                content_identity,
                relative_path=str(candidates[index]["relative_path"]),
            )

    if upload_verifications:
        verification_results = await asyncio.gather(
            *(awaitable for _index, awaitable in upload_verifications)
        )
        for (index, _awaitable), verified in zip(
            upload_verifications,
            verification_results,
            strict=True,
        ):
            if verified is not True:
                relative_path = str(candidates[index]["relative_path"])
                candidates[index]["artifact"] = _untrusted_upload_artifact(
                    relative_path,
                    reason="upload_bytes_provenance_mismatch",
                )
            else:
                # Only verified current bytes may export the independent DB
                # checksum to identity consumers. A trusted label alone is not
                # a complete source binding.
                row = upload_provenance[str(candidates[index]["storage_key"])]["artifact"]
                candidates[index]["artifact"]["sha256"] = _canonical_sha256(row.checksum)

    contract_reads: list[tuple[dict[str, Any], Any]] = []
    for candidate in candidates:
        storage_key = str(candidate["storage_key"])
        relative_path = str(candidate["relative_path"])
        meta = candidate["meta"]
        artifact = candidate["artifact"]
        if artifact is not None:
            if artifact.get("type") == "design_handoff":
                artifact.update(
                    await asyncio.to_thread(
                        _load_design_handoff_entry_metadata,
                        storage_key,
                        int(meta.size_bytes),
                    )
                )
            artifact_inventory.append(artifact)
            if artifact.get("identity_projection") == "code_design_context":
                contract_reads.append(
                    (
                        artifact,
                        asyncio.to_thread(
                            _read_inventory_contract_identity,
                            storage_key,
                            int(meta.size_bytes),
                            str(artifact.get("type") or ""),
                        ),
                    )
                )

    if contract_reads:
        identities = await asyncio.gather(
            *(awaitable for _artifact, awaitable in contract_reads)
        )
        for (artifact, _awaitable), identity in zip(
            contract_reads, identities, strict=True
        ):
            artifact.update(identity)

    await _annotate_code_design_review_provenance(
        user_id=user_id,
        session_id=session_id,
        artifact_inventory=artifact_inventory,
    )
    await _annotate_authenticated_automation_confirmations(
        user_id=user_id,
        session_id=session_id,
        artifact_inventory=artifact_inventory,
    )

    return objects, artifact_inventory
