"""Hash-bound materialization of model-authored uploaded-input semantics."""

from __future__ import annotations

import copy
import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from contracts.input_inventory import (
    InputInventory,
    InputInventoryProducer,
    InputSemanticAssignments,
    InputSemanticContractRef,
    InputSemanticRole,
    OligoRecord,
    OligoSet,
    TargetCandidate,
    TargetSet,
    UploadedFileKind,
)


_REPO_ROOT = Path(__file__).resolve().parents[1]
_CONTRACT_RELATIVE_PATH = (
    "skills/uploaded-input-inspection/contracts/semantic-classification.v1.json"
)
_CONTRACT_SCHEMA = "uploaded_input_semantic_contract.v1"
_OWNER_SKILL = "uploaded-input-inspection"
_SEMANTIC_PRODUCER_ID = "uploaded-input-inspection.semantic-materializer.v1"


class UploadedInputSemanticError(ValueError):
    """Structural facts or contextual assignments violate the Skill contract."""


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


@lru_cache(maxsize=1)
def load_uploaded_input_semantic_contract() -> dict[str, Any]:
    """Load and validate the exact semantic-assignment contract owned by the Skill."""

    path = (_REPO_ROOT / _CONTRACT_RELATIVE_PATH).resolve()
    if not path.is_file() or not path.is_relative_to((_REPO_ROOT / "skills").resolve()):
        raise UploadedInputSemanticError(
            "uploaded-input-inspection semantic contract is unavailable"
        )
    raw = path.read_bytes()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise UploadedInputSemanticError(
            "uploaded-input-inspection semantic contract is malformed"
        ) from exc
    if not isinstance(payload, Mapping):
        raise UploadedInputSemanticError("semantic contract must be an object")
    contract = copy.deepcopy(dict(payload))
    expected_scalars = {
        "schema_version": _CONTRACT_SCHEMA,
        "skill_name": _OWNER_SKILL,
        "input_inventory_schema": "input_inventory.v2",
        "structural_facts_schema": "uploaded_file_structural_facts.v1",
        "assignment_schema": "uploaded_input_semantic_assignments.v1",
        "output_inventory_schema": "input_inventory.v2",
        "fact_reference_policy": "exact",
        "source_coverage": "each_uploaded_file",
    }
    for field, expected in expected_scalars.items():
        if contract.get(field) != expected:
            raise UploadedInputSemanticError(
                f"semantic contract has invalid {field}"
            )

    roles = contract.get("semantic_roles")
    if not isinstance(roles, list) or any(not isinstance(role, Mapping) for role in roles):
        raise UploadedInputSemanticError("semantic contract requires semantic_roles")
    role_ids = [str(role.get("id") or "").strip() for role in roles]
    expected_roles = [role.value for role in InputSemanticRole]
    if len(role_ids) != len(set(role_ids)) or set(role_ids) != set(expected_roles):
        raise UploadedInputSemanticError("semantic contract role vocabulary is invalid")

    requirements = contract.get("assignment_requirements")
    if not isinstance(requirements, Mapping):
        raise UploadedInputSemanticError(
            "semantic contract requires assignment_requirements"
        )
    if (
        requirements.get("evidence_fact_ids") != "non_empty"
        or requirements.get("rationale") != "non_empty"
        or requirements.get("confidence") != "explicit"
        or requirements.get("sequence_kind_compatibility") != "observed_alphabet"
        or requirements.get("sequence_roles_require")
        != ["display_name", "sequence_kind"]
    ):
        raise UploadedInputSemanticError(
            "semantic contract assignment requirements are invalid"
        )

    contract["contract_ref"] = {
        "path": _CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
    }
    return contract


def semantic_contract_ref() -> dict[str, str]:
    """Return the path-plus-SHA binding used by both inspection calls."""

    return dict(load_uploaded_input_semantic_contract()["contract_ref"])


def semantic_inventory_producer_binding() -> dict[str, Any]:
    """Return the producer identity shared by materialization and consumers.

    The assignment digest is specific to one inventory and must be validated
    separately. Skill ownership and the installed contract are not Planner
    recipes and must come from the same authority that writes the inventory.
    """

    return {
        "producer_kind": "skill_semantic_materializer",
        "producer_id": _SEMANTIC_PRODUCER_ID,
        "skill_name": _OWNER_SKILL,
        "contract_ref": semantic_contract_ref(),
    }


def _fact_index(
    inventory: InputInventory,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    facts: dict[str, dict[str, Any]] = {}
    fact_sources: dict[str, str] = {}

    def add(fact_id: str, payload: dict[str, Any], source_key: str) -> None:
        if fact_id in facts:
            raise UploadedInputSemanticError(
                f"structural inventory contains duplicate fact_id: {fact_id}"
            )
        facts[fact_id] = payload
        fact_sources[fact_id] = source_key

    for uploaded_file in inventory.uploaded_files:
        structural = uploaded_file.structural_facts
        if structural is None:
            raise UploadedInputSemanticError(
                f"structural facts are missing for {uploaded_file.source_key}"
            )
        add(
            structural.file_fact_id,
            {"kind": "file", "file": uploaded_file},
            uploaded_file.source_key,
        )
        for column in structural.columns:
            add(
                column.column_fact_id,
                {"kind": "column", "column": column, "file": uploaded_file},
                uploaded_file.source_key,
            )
        for record in structural.records:
            add(
                record.record_fact_id,
                {"kind": "record", "record": record, "file": uploaded_file},
                uploaded_file.source_key,
            )
            for field in record.fields:
                add(
                    field.field_fact_id,
                    {
                        "kind": "field",
                        "field": field,
                        "record": record,
                        "file": uploaded_file,
                    },
                    uploaded_file.source_key,
                )
    return facts, fact_sources


def _fact_alias_index(inventory: InputInventory) -> dict[str, str]:
    """Map human-readable field references to their canonical field_fact_id.

    The canonical field id is ``{record_fact_id}.field.{integer_position}``, an
    opaque index. Models reliably know *which* field they mean by its column
    name (``sequence``, ``header``, ``select_ids``) and write
    ``{record_fact_id}.field.{column_name}`` instead. Build an alias from the
    inventory so the harness can resolve that natural reference to the exact
    canonical id. An alias is registered only when the column name is unique in
    its record and does not collide with a real fact_id, so resolution stays
    unambiguous and an alias can never invent a field that was not inspected.
    """

    alias: dict[str, str] = {}
    real_ids: set[str] = set()
    ambiguous: set[str] = set()
    for uploaded_file in inventory.uploaded_files:
        structural = uploaded_file.structural_facts
        if structural is None:
            continue
        for record in structural.records:
            real_ids.add(record.record_fact_id)
            for field in record.fields:
                real_ids.add(field.field_fact_id)
                name = str(getattr(field, "column_name", "") or "").strip()
                if not name:
                    continue
                candidate = f"{record.record_fact_id}.field.{name}"
                if candidate in alias and alias[candidate] != field.field_fact_id:
                    ambiguous.add(candidate)
                    continue
                alias[candidate] = field.field_fact_id
    return {
        candidate: target
        for candidate, target in alias.items()
        if candidate not in ambiguous and candidate not in real_ids
    }


def _normalized_assigned_sequence(value: str) -> str:
    return "".join(value.split()).upper()


def _validate_sequence_kind_compatibility(field: Any, sequence_kind: Any) -> None:
    compatible = set(field.content.compatible_alphabets)
    required = {
        "dna": "dna_iupac",
        "rna": "rna_iupac",
        "protein": "protein_letters",
    }.get(str(getattr(sequence_kind, "value", sequence_kind)))
    if required is not None and required not in compatible:
        raise UploadedInputSemanticError(
            "assigned sequence_kind is incompatible with the observed alphabet"
        )
    if str(getattr(sequence_kind, "value", sequence_kind)) == "mixed":
        observed = set(field.content.alphabet_symbols)
        if not observed or not observed <= set("ACGTUNRYSWKMBDHV"):
            raise UploadedInputSemanticError(
                "mixed sequence assignments require an observed nucleic-acid alphabet"
            )


def materialize_semantic_inventory(
    structural_inventory: InputInventory | Mapping[str, Any],
    raw_assignments: InputSemanticAssignments | Mapping[str, Any],
) -> InputInventory:
    """Apply exact model-authored roles without inferring semantics from content."""

    inventory = (
        structural_inventory
        if isinstance(structural_inventory, InputInventory)
        else InputInventory.model_validate(structural_inventory)
    )
    assignments = (
        raw_assignments
        if isinstance(raw_assignments, InputSemanticAssignments)
        else InputSemanticAssignments.model_validate(raw_assignments)
    )
    contract = load_uploaded_input_semantic_contract()
    if inventory.schema_version != contract["input_inventory_schema"]:
        raise UploadedInputSemanticError("input inventory schema does not match the Skill")
    if inventory.semantic_status != "requires_semantic_classification":
        raise UploadedInputSemanticError(
            "semantic assignments can only be applied to structural inventory"
        )
    if inventory.target_sets or inventory.oligo_sets:
        raise UploadedInputSemanticError(
            "structural inventory cannot contain pre-classified targets or oligos"
        )

    facts, fact_sources = _fact_index(inventory)

    # The contract binding and each fact's owning source_key are authoritative
    # runtime metadata the harness already holds: the contract is the single
    # installed Skill contract, and ``fact_sources`` is the exact fact_id ->
    # source_key ownership map built from the structural inventory. Requiring the
    # model to transcribe these verbatim adds a failure mode (a 64-hex sha256 or
    # source key copied by hand) without adding any integrity guarantee, because
    # every downstream consumer already stamps the harness-owned values. Stamp
    # the authoritative contract binding, and derive each assignment's source_key
    # from the fact it cites. The model still must cite a real ``fact_id``; an
    # unknown one is rejected below, so classification remains model-authored and
    # cannot be hallucinated. This keeps the fail-closed provenance guarantee and
    # removes the mechanical transcription the LLM is unreliable at.
    # Resolve human-readable field references (``...field.sequence``) to the
    # canonical opaque index (``...field.1``). Only aliases built from this
    # inventory resolve, so a reference to a field that was never inspected
    # still fails as unknown below. The integer index carries no meaning the
    # model can know without transcribing it; the column name does.
    fact_aliases = _fact_alias_index(inventory)

    def _resolve(fact_ref: str) -> str:
        if fact_ref in facts:
            return fact_ref
        return fact_aliases.get(fact_ref, fact_ref)

    assignments.contract_ref = InputSemanticContractRef.model_validate(
        contract["contract_ref"]
    )
    for assignment in assignments.assignments:
        assignment.fact_id = _resolve(assignment.fact_id)
        assignment.evidence_fact_ids = [
            _resolve(fact_ref) for fact_ref in assignment.evidence_fact_ids
        ]
        owner = fact_sources.get(assignment.fact_id)
        if owner is not None:
            assignment.source_key = owner

    assignments_sha256 = "sha256:" + hashlib.sha256(
        _canonical_json(assignments.model_dump(mode="json"))
    ).hexdigest()
    source_keys = {uploaded_file.source_key for uploaded_file in inventory.uploaded_files}
    uploaded_files_by_source = {
        uploaded_file.source_key: uploaded_file
        for uploaded_file in inventory.uploaded_files
    }
    covered_sources: set[str] = set()
    assigned_sequence_facts: set[str] = set()
    target_groups: dict[tuple[str, str], list[TargetCandidate]] = {}
    oligo_groups: dict[tuple[str, str], list[OligoRecord]] = {}
    target_group_names: dict[tuple[str, str], str] = {}
    oligo_group_names: dict[tuple[str, str], str] = {}

    for assignment in assignments.assignments:
        fact = facts.get(assignment.fact_id)
        if fact is None:
            raise UploadedInputSemanticError(
                f"semantic assignment references unknown fact_id: {assignment.fact_id}"
            )
        if assignment.source_key not in source_keys:
            raise UploadedInputSemanticError(
                f"semantic assignment references unknown source_key: {assignment.source_key}"
            )
        if fact_sources[assignment.fact_id] != assignment.source_key:
            raise UploadedInputSemanticError(
                "semantic assignment source_key does not own its primary fact"
            )
        missing_evidence = [
            fact_id
            for fact_id in assignment.evidence_fact_ids
            if fact_id not in facts
        ]
        if missing_evidence:
            raise UploadedInputSemanticError(
                "semantic assignment references unknown evidence facts: "
                + ", ".join(missing_evidence)
            )
        covered_sources.add(assignment.source_key)

        if assignment.semantic_role == InputSemanticRole.CONTEXT_ONLY:
            continue
        if fact["file"].file_kind == UploadedFileKind.JSON:
            raise UploadedInputSemanticError("JSON literals can only be assigned as context")
        if fact["kind"] != "field":
            raise UploadedInputSemanticError(
                "target and oligo assignments must reference an exact field fact"
            )
        if assignment.fact_id in assigned_sequence_facts:
            raise UploadedInputSemanticError(
                f"sequence fact has multiple semantic roles: {assignment.fact_id}"
            )
        assigned_sequence_facts.add(assignment.fact_id)
        field = fact["field"]
        _validate_sequence_kind_compatibility(field, assignment.sequence_kind)
        sequence = _normalized_assigned_sequence(field.value)
        if not sequence:
            raise UploadedInputSemanticError("assigned sequence field is empty")
        group_id = str(assignment.group_id or "").strip() or "group"
        group_key = (assignment.source_key, group_id)
        evidence = [
            assignment.rationale,
            *[f"fact:{fact_id}" for fact_id in assignment.evidence_fact_ids],
        ]
        uploaded_file = uploaded_files_by_source[assignment.source_key]
        uploaded_metadata = uploaded_file.metadata
        source_file_sha256 = str(
            uploaded_metadata.get("source_file_sha256") or ""
        ).strip().lower()
        if not source_file_sha256.startswith("sha256:"):
            raise UploadedInputSemanticError(
                "uploaded source is missing a verified source_file_sha256"
            )
        source_size_bytes = uploaded_metadata.get("source_size_bytes")
        if source_size_bytes != uploaded_file.size_bytes:
            raise UploadedInputSemanticError(
                "uploaded source size metadata does not match structural facts"
            )
        sequence_sha256 = "sha256:" + hashlib.sha256(
            sequence.encode("ascii")
        ).hexdigest()
        common_metadata = {
            "input_inventory_id": inventory.inventory_id,
            "source_key": assignment.source_key,
            "source_file_sha256": source_file_sha256,
            "source_size_bytes": source_size_bytes,
            "sequence_sha256": sequence_sha256,
            "semantic_assignment_id": assignment.assignment_id,
            "semantic_fact_id": assignment.fact_id,
            "semantic_evidence_fact_ids": list(assignment.evidence_fact_ids),
            "semantic_rationale": assignment.rationale,
            "semantic_contract_ref": copy.deepcopy(contract["contract_ref"]),
            "semantic_assignments_sha256": assignments_sha256,
        }

        if assignment.semantic_role == InputSemanticRole.TARGET_SEQUENCE:
            target_group_names.setdefault(group_key, group_id)
            target_groups.setdefault(group_key, []).append(
                TargetCandidate(
                    name=str(assignment.display_name),
                    source="uploaded_file",
                    source_key=assignment.source_key,
                    source_record_id=assignment.fact_id,
                    sequence=sequence,
                    sequence_kind=assignment.sequence_kind,
                    confidence=assignment.confidence,
                    evidence=evidence,
                    metadata=common_metadata,
                )
            )
        elif assignment.semantic_role == InputSemanticRole.OLIGO_SEQUENCE:
            oligo_group_names.setdefault(group_key, group_id)
            oligo_groups.setdefault(group_key, []).append(
                OligoRecord(
                    oligo_id=str(assignment.display_name),
                    sequence=sequence,
                    target_id=assignment.target_id,
                    direction=assignment.direction,
                    order_index=len(oligo_groups.get(group_key, [])),
                    source_key=assignment.source_key,
                    source_sheet=fact["record"].source_sheet,
                    source_row=fact["record"].source_row,
                    metadata=common_metadata,
                )
            )

    missing_sources = sorted(source_keys - covered_sources)
    if missing_sources:
        raise UploadedInputSemanticError(
            "semantic assignments do not cover every uploaded source: "
            + ", ".join(missing_sources)
        )

    target_sets = [
        TargetSet(
            name=target_group_names[group_key],
            candidates=candidates,
            source_keys=[group_key[0]],
            requires_user_selection=len(candidates) > 1,
            metadata={
                "semantic_group_id": group_key[1],
                "semantic_contract_ref": copy.deepcopy(contract["contract_ref"]),
                "semantic_assignments_sha256": assignments_sha256,
                "input_inventory_id": inventory.inventory_id,
            },
        )
        for group_key, candidates in target_groups.items()
    ]
    oligo_sets = [
        OligoSet(
            name=oligo_group_names[group_key],
            target_id=next(
                (
                    record.target_id
                    for record in records
                    if str(record.target_id or "").strip()
                ),
                None,
            ),
            source_key=group_key[0],
            records=records,
            metadata={
                "semantic_group_id": group_key[1],
                "semantic_contract_ref": copy.deepcopy(contract["contract_ref"]),
                "semantic_assignments_sha256": assignments_sha256,
                "input_inventory_id": inventory.inventory_id,
            },
        )
        for group_key, records in oligo_groups.items()
    ]

    return inventory.model_copy(
        update={
            "semantic_status": "semantically_classified",
            "producer": InputInventoryProducer(
                **semantic_inventory_producer_binding(),
                assignments_sha256=assignments_sha256,
            ),
            "semantic_assignments": assignments,
            "target_sets": target_sets,
            "oligo_sets": oligo_sets,
        },
        deep=True,
    )


__all__ = [
    "semantic_inventory_producer_binding",
    "UploadedInputSemanticError",
    "load_uploaded_input_semantic_contract",
    "materialize_semantic_inventory",
    "semantic_contract_ref",
]
