#!/usr/bin/env python3
"""Resolve UniProt/NCBI/user sequence evidence into one identity bundle.

The script is deliberately local-only: it consumes JSON files produced by search
skills and writes deterministic artifacts for downstream design. It does not
query external services and does not silently treat protein-only evidence as a
DNA/CDS source.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import re
import sys
from pathlib import Path
from typing import Any, Mapping

# Direct script execution sets sys.path[0] to this scripts directory.  Add the
# repository root in local/test layouts; packaged workers already expose
# contracts on PYTHONPATH.
_REPO_ROOT = Path(__file__).resolve().parents[3]
if (_REPO_ROOT / "contracts").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from contracts.sequence_identity import (
    SequenceIdentityV3,
    extract_insdc_location,
    normalize_sequence,
)
from contracts.sequence_discovery import derive_target_intent


DNA_ALPHABET = set("ACGTN")
PROTEIN_ALPHABET = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ*")
_INPUT_CONTRACT_PATH = (
    Path(__file__).resolve().parent.parent
    / "contracts"
    / "sequence_source_input.v1.json"
)
_INPUT_CONTRACT_RELATIVE_PATH = (
    "skills/uniprot-search/contracts/sequence_source_input.v1.json"
)
_INPUT_CONTRACT_ID = "uniprot-search.sequence-source-input.v1"
_REVIEW_CONTRACT_PATH = (
    Path(__file__).resolve().parent.parent
    / "contracts"
    / "sequence_identity_review.v1.json"
)
_REVIEW_CONTRACT_RELATIVE_PATH = (
    "skills/uniprot-search/contracts/sequence_identity_review.v1.json"
)
_REVIEW_CONTRACT_ID = "uniprot-search.sequence-identity-review.v1"
_UPLOAD_SOURCE_KEY_RE = re.compile(
    r"^uploads/(?P<sha256>[0-9a-f]{64})/(?P<file_name>[^/]+)$",
    re.IGNORECASE,
)
_SHA256_REF_RE = re.compile(r"^(?:sha256:)?(?P<sha256>[0-9a-f]{64})$", re.IGNORECASE)
_UPLOADED_INPUT_SCHEMA = "input_inventory.v2"
_UPLOADED_INPUT_SEMANTIC_SCHEMA = "uploaded_input_semantic_assignments.v1"
_UPLOADED_INPUT_PRODUCER_ID = (
    "uploaded-input-inspection.semantic-materializer.v1"
)
_UPLOADED_INPUT_SKILL = "uploaded-input-inspection"

_RESOLUTION_MODE_LEGACY = "legacy"
_RESOLUTION_MODE_DISCOVERY = "discovery_candidates"
_RESOLUTION_MODE_SELECTED_IDENTITY = "selected_identity"
_RESOLUTION_MODES = {
    _RESOLUTION_MODE_LEGACY,
    _RESOLUTION_MODE_DISCOVERY,
    _RESOLUTION_MODE_SELECTED_IDENTITY,
}


def _input_contract_binding(interaction_id: str) -> dict[str, str]:
    content = _INPUT_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _INPUT_CONTRACT_ID
        or payload.get("owner_skill") != "uniprot-search"
        or interaction_id not in (payload.get("interactions") or {})
    ):
        raise ValueError("sequence_source_input_contract_invalid")
    return {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _INPUT_CONTRACT_ID,
        "interaction_id": interaction_id,
        "owner_skill": "uniprot-search",
        "path": _INPUT_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }


def _review_contract_binding(interaction_id: str) -> dict[str, str]:
    content = _REVIEW_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    interaction = (
        (payload.get("interactions") or {}).get(interaction_id)
        if isinstance(payload, dict)
        else None
    )
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _REVIEW_CONTRACT_ID
        or payload.get("owner_skill") != "uniprot-search"
        or not isinstance(interaction, dict)
        or interaction.get("kind")
        != (
            "selection"
            if interaction_id
            in {"candidate_set_selection", "candidate_source_selection"}
            else "review"
        )
        or interaction.get("review_type") != "sequence_selection"
    ):
        raise ValueError("sequence_identity_review_contract_invalid")
    return {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _REVIEW_CONTRACT_ID,
        "interaction_id": interaction_id,
        "owner_skill": "uniprot-search",
        "path": _REVIEW_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }


def _bind_candidate_selection_interaction(
    review_payload: dict[str, Any],
) -> dict[str, Any]:
    """Bind selectable candidate rows to the Skill-owned response contract."""

    rows = review_payload.get("candidates")
    eligible_rows = [
        row
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
        and row.get("eligible") is True
        and not row.get("disqualification_reason")
        and re.fullmatch(
            r"[0-9a-fA-F]{64}",
            str(row.get("sequence_sha256") or "").strip(),
        )
    ]
    selection_mode = str(review_payload.get("selection_mode") or "").strip()
    interaction_id = (
        "candidate_set_selection"
        if selection_mode == "multiple"
        else "candidate_source_selection"
        if selection_mode == "single"
        else ""
    )
    if (
        review_payload.get("decision") == "requires_review"
        and interaction_id
        and review_payload.get("selection_subject") == "source_record"
        and eligible_rows
        and not review_payload.get("interaction_contract")
    ):
        binding = _review_contract_binding(interaction_id)
        review_payload["review_type"] = "sequence_selection"
        review_payload["review_contract_required"] = True
        review_payload["review_contract_id"] = binding["contract_id"]
        review_payload["review_contract"] = binding
        review_payload["interaction_contract"] = binding
    return review_payload


def _review_interaction_result_fields(
    review_payload: dict[str, Any],
) -> dict[str, Any]:
    """Expose the exact inline review and any hash-bound Skill declaration."""

    result: dict[str, Any] = {"review": json.loads(json.dumps(review_payload))}
    for key in (
        "review_contract_required",
        "review_contract_id",
        "review_contract",
        "interaction_contract",
    ):
        if key in review_payload:
            result[key] = json.loads(json.dumps(review_payload[key]))
    return result

_STANDARD_CODON_TABLE = {
    "TTT": "F", "TTC": "F", "TTA": "L", "TTG": "L",
    "TCT": "S", "TCC": "S", "TCA": "S", "TCG": "S",
    "TAT": "Y", "TAC": "Y", "TAA": "*", "TAG": "*",
    "TGT": "C", "TGC": "C", "TGA": "*", "TGG": "W",
    "CTT": "L", "CTC": "L", "CTA": "L", "CTG": "L",
    "CCT": "P", "CCC": "P", "CCA": "P", "CCG": "P",
    "CAT": "H", "CAC": "H", "CAA": "Q", "CAG": "Q",
    "CGT": "R", "CGC": "R", "CGA": "R", "CGG": "R",
    "ATT": "I", "ATC": "I", "ATA": "I", "ATG": "M",
    "ACT": "T", "ACC": "T", "ACA": "T", "ACG": "T",
    "AAT": "N", "AAC": "N", "AAA": "K", "AAG": "K",
    "AGT": "S", "AGC": "S", "AGA": "R", "AGG": "R",
    "GTT": "V", "GTC": "V", "GTA": "V", "GTG": "V",
    "GCT": "A", "GCC": "A", "GCA": "A", "GCG": "A",
    "GAT": "D", "GAC": "D", "GAA": "E", "GAG": "E",
    "GGT": "G", "GGC": "G", "GGA": "G", "GGG": "G",
}
_SUPPORTED_TRANSLATION_TABLES = {1, 11}
_START_CODONS = {
    1: {"ATG", "CTG", "TTG"},
    11: {"ATG", "ATA", "ATC", "ATT", "CTG", "GTG", "TTG"},
}

_EXACT_PROVIDER_MATCH_EVIDENCE = {
    "exact_gene_name",
    "exact_identity_gene_name",
    "exact_protein_name",
    "exact_provider_alias",
}

# Candidate relevance hard filters (search stage). These enforce the SKILL.md
# rules deterministically so wrong-class / fragment / partial / truncated hits
# never reach downstream design regardless of LLM adherence:
#  - "-like" family look-alikes (e.g. "luciferase-like") are a different class;
#  - Fragment / partial-CDS records cannot be assembled into a functional gene;
#  - entries far shorter than the family's full-length reference are truncated.
# After _normalize, "luciferase-like" -> "luciferase like", so a standalone
# "like" token flags the look-alike without touching "luciferin-monooxygenase".
_LIKE_RE = re.compile(r"\blike\b")
# Entries shorter than this fraction of the (per-kind) full-length reference are
# dropped as truncated. 0.6 keeps genuine size variation while removing e.g. a
# ~230 aa hit against a ~550 aa family, or a 672 bp fragment against a ~1650 bp CDS.
_SHORT_LENGTH_RATIO = 0.6

# A full-length target translation independently supported by two stable
# accessions is strong evidence.  If another complete CDS strictly contains
# that consensus plus a substantial extension, it represents a fusion/extended
# construct rather than the bare requested target.  This structural gate is
# deliberately more conservative than a generic upper-length cutoff, which can
# misclassify naturally length-variable families.
_TRANSLATION_CONSENSUS_MIN_ACCESSIONS = 2
_TRANSLATION_SUPERSEQUENCE_MIN_EXTRA_AA = 20
_TRANSLATION_SUPERSEQUENCE_RATIO_NUM = 6
_TRANSLATION_SUPERSEQUENCE_RATIO_DEN = 5  # observed/core >= 1.2

# Tokens that describe a broad molecular class but do not by themselves bind a
# multi-word requested identity.  A one-word request (for example, "luciferase")
# may still match that exact token; for "target enzyme A", however, sharing only
# "enzyme" is not evidence that candidate B is the requested target.
_GENERIC_TARGET_TOKENS = {
    "candidate",
    "cds",
    "complete",
    "construct",
    "enzyme",
    "family",
    "gene",
    "protein",
    "putative",
    "recombinant",
    "sequence",
    "subunit",
    "synthetic",
    "target",
}

def _normalize(text: Any) -> str:
    return " ".join(str(text or "").replace("_", " ").replace("-", " ").lower().split())


def _slugify(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", (value or "").strip()).strip("_").lower()
    return slug or "target"


def _candidate_row_id(candidate: Mapping[str, Any]) -> str | None:
    """Derive a stable row identity scoped by target and exact sequence bytes."""

    candidate_id = str(candidate.get("candidate_id") or "").strip()
    target = str(candidate.get("requested_target") or "").strip()
    accession = str(
        candidate.get("source_accession") or candidate.get("accession") or ""
    ).strip()
    sequence_sha = str(candidate.get("sequence_sha256") or "").strip().lower()
    if not candidate_id or not target or not accession or not re.fullmatch(
        r"[0-9a-f]{64}", sequence_sha
    ):
        return None
    raw = json.dumps(
        {
            "resolver_candidate_id": candidate_id,
            "requested_target": target,
            "accession": accession,
            "sequence_sha256": sequence_sha,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sequence-candidate-row:" + hashlib.sha256(raw).hexdigest()


def _accession_parts(value: object) -> tuple[str | None, str | None]:
    """Return stable accession and optional explicit version."""

    accession = str(value or "").strip()
    if not accession:
        return None, None
    if re.fullmatch(r".+\.\d+", accession):
        return accession.rsplit(".", 1)[0], accession
    return accession, None


def _load_json(path: str) -> dict[str, Any]:
    if not path:
        return {}
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    return data if isinstance(data, dict) else {}


def _canonical_sha256_ref(value: Any, *, field: str) -> str:
    match = _SHA256_REF_RE.fullmatch(str(value or "").strip())
    if match is None:
        raise ValueError(f"input_inventory_invalid_{field}")
    return "sha256:" + match.group("sha256").lower()


def _canonical_json_sha256(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _installed_uploaded_input_semantic_contract_ref() -> dict[str, str]:
    """Return the exact installed semantic contract accepted from inventory."""

    relative = Path(
        "skills/uploaded-input-inspection/contracts/"
        "semantic-classification.v1.json"
    )
    candidates = [
        _REPO_ROOT / relative,
        Path(__file__).resolve().parents[2]
        / "uploaded-input-inspection"
        / "contracts"
        / "semantic-classification.v1.json",
    ]
    paths = [path for path in candidates if path.is_file()]
    if not paths:
        raise ValueError("uploaded_input_semantic_contract_unavailable")
    path = paths[0]
    raw = path.read_bytes()
    payload = json.loads(raw.decode("utf-8"))
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version")
        != "uploaded_input_semantic_contract.v1"
        or payload.get("skill_name") != _UPLOADED_INPUT_SKILL
        or payload.get("input_inventory_schema") != _UPLOADED_INPUT_SCHEMA
        or payload.get("assignment_schema")
        != _UPLOADED_INPUT_SEMANTIC_SCHEMA
    ):
        raise ValueError("uploaded_input_semantic_contract_invalid")
    return {
        "path": relative.as_posix(),
        "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
    }


def _inventory_source_path(inventory_path: Path, source_key: str) -> Path:
    """Resolve one content-addressed upload beside a workspace inventory."""

    relative = Path(source_key)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("input_inventory_unsafe_source_key")
    roots: list[Path] = []
    workspace = Path("/home/user/bucket")
    try:
        inventory_path.resolve(strict=False).relative_to(workspace)
    except ValueError:
        pass
    else:
        roots.append(workspace)
    roots.extend(inventory_path.parent.parents)
    roots.insert(0, inventory_path.parent)
    matches: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        candidate = (root / relative).resolve(strict=False)
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            candidate.relative_to(root.resolve(strict=False))
        except ValueError:
            continue
        if candidate.is_file() and not candidate.is_symlink():
            matches.append(candidate)
    if len(matches) != 1:
        raise ValueError("input_inventory_source_file_not_unique")
    return matches[0]


def _from_input_inventory(
    path: str,
    *,
    expected_sha256: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Validate hash-bound uploaded targets and map them to resolver candidates."""

    inventory_path = Path(path).expanduser().resolve(strict=True)
    raw = inventory_path.read_bytes()
    inventory_sha256 = "sha256:" + hashlib.sha256(raw).hexdigest()
    if expected_sha256 and _canonical_sha256_ref(
        expected_sha256,
        field="expected_input_inventory_sha256",
    ) != inventory_sha256:
        raise ValueError("input_inventory_artifact_sha256_mismatch")
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("input_inventory_root_must_be_object")
    if (
        payload.get("schema_version") != _UPLOADED_INPUT_SCHEMA
        or payload.get("semantic_status") != "semantically_classified"
    ):
        raise ValueError("input_inventory_not_semantically_classified")

    installed_contract_ref = _installed_uploaded_input_semantic_contract_ref()
    producer = payload.get("producer")
    assignments = payload.get("semantic_assignments")
    if (
        not isinstance(producer, dict)
        or producer.get("producer_kind") != "skill_semantic_materializer"
        or producer.get("producer_id") != _UPLOADED_INPUT_PRODUCER_ID
        or producer.get("skill_name") != _UPLOADED_INPUT_SKILL
        or producer.get("contract_ref") != installed_contract_ref
        or not isinstance(assignments, dict)
        or assignments.get("schema_version")
        != _UPLOADED_INPUT_SEMANTIC_SCHEMA
        or assignments.get("contract_ref") != installed_contract_ref
    ):
        raise ValueError("input_inventory_semantic_binding_invalid")
    assignments_sha256 = _canonical_json_sha256(assignments)
    if _canonical_sha256_ref(
        producer.get("assignments_sha256"),
        field="assignments_sha256",
    ) != assignments_sha256:
        raise ValueError("input_inventory_assignments_sha256_mismatch")

    uploaded_files = payload.get("uploaded_files")
    if not isinstance(uploaded_files, list) or not uploaded_files:
        raise ValueError("input_inventory_uploaded_files_missing")
    uploaded_by_key = {
        str(item.get("source_key") or ""): item
        for item in uploaded_files
        if isinstance(item, dict) and str(item.get("source_key") or "")
    }
    target_sets = payload.get("target_sets")
    if not isinstance(target_sets, list) or not target_sets:
        raise ValueError("input_inventory_target_sets_missing")

    inventory_id = str(payload.get("inventory_id") or "").strip()
    if not inventory_id:
        raise ValueError("input_inventory_id_missing")
    candidates: list[dict[str, Any]] = []
    verified_sources: dict[str, dict[str, Any]] = {}

    def structural_field_value(
        uploaded_file: dict[str, Any],
        fact_id: str,
    ) -> str | None:
        structural = uploaded_file.get("structural_facts")
        if not isinstance(structural, dict):
            return None
        for record in structural.get("records") or []:
            if not isinstance(record, dict):
                continue
            for field in record.get("fields") or []:
                if (
                    isinstance(field, dict)
                    and str(field.get("field_fact_id") or "") == fact_id
                ):
                    return str(field.get("value") or "")
        return None

    for target_set in target_sets:
        if not isinstance(target_set, dict):
            raise ValueError("input_inventory_target_set_invalid")
        target_set_candidates = target_set.get("candidates")
        if not isinstance(target_set_candidates, list):
            raise ValueError("input_inventory_target_candidates_invalid")
        for raw_candidate in target_set_candidates:
            if not isinstance(raw_candidate, dict):
                raise ValueError("input_inventory_target_candidate_invalid")
            if raw_candidate.get("source") != "uploaded_file":
                continue
            source_key = str(raw_candidate.get("source_key") or "").strip()
            source_record_id = str(
                raw_candidate.get("source_record_id") or ""
            ).strip()
            source_match = _UPLOAD_SOURCE_KEY_RE.fullmatch(source_key)
            uploaded_file = uploaded_by_key.get(source_key)
            metadata = raw_candidate.get("metadata")
            if (
                source_match is None
                or not source_record_id
                or not isinstance(uploaded_file, dict)
                or not isinstance(metadata, dict)
            ):
                raise ValueError("input_inventory_uploaded_candidate_unbound")
            uploaded_metadata = uploaded_file.get("metadata")
            if not isinstance(uploaded_metadata, dict):
                raise ValueError("input_inventory_uploaded_file_metadata_missing")

            key_sha256 = "sha256:" + source_match.group("sha256").lower()
            source_file_sha256 = _canonical_sha256_ref(
                metadata.get("source_file_sha256"),
                field="source_file_sha256",
            )
            if (
                source_file_sha256 != key_sha256
                or _canonical_sha256_ref(
                    uploaded_metadata.get("source_file_sha256"),
                    field="uploaded_file_sha256",
                )
                != key_sha256
                or metadata.get("source_key") != source_key
                or uploaded_metadata.get("source_key") != source_key
                or metadata.get("input_inventory_id") != inventory_id
                or metadata.get("semantic_contract_ref")
                != installed_contract_ref
                or metadata.get("semantic_assignments_sha256")
                != assignments_sha256
            ):
                raise ValueError("input_inventory_uploaded_provenance_mismatch")

            source_path = _inventory_source_path(inventory_path, source_key)
            source_bytes = source_path.read_bytes()
            source_size_bytes = len(source_bytes)
            declared_size = uploaded_file.get("size_bytes")
            if (
                isinstance(declared_size, bool)
                or not isinstance(declared_size, int)
                or declared_size != source_size_bytes
                or metadata.get("source_size_bytes") != source_size_bytes
                or uploaded_metadata.get("source_size_bytes")
                != source_size_bytes
                or "sha256:" + hashlib.sha256(source_bytes).hexdigest()
                != source_file_sha256
            ):
                raise ValueError("input_inventory_uploaded_bytes_mismatch")

            sequence = normalize_sequence(
                str(raw_candidate.get("sequence") or "")
            )
            sequence_kind = str(
                raw_candidate.get("sequence_kind") or ""
            ).strip().lower()
            if not sequence or sequence_kind not in {"dna", "protein"}:
                raise ValueError("input_inventory_sequence_kind_invalid")
            observed_field_value = structural_field_value(
                uploaded_file,
                source_record_id,
            )
            if (
                observed_field_value is None
                or normalize_sequence(observed_field_value) != sequence
            ):
                raise ValueError("input_inventory_structural_fact_mismatch")
            observed_sequence_sha256 = "sha256:" + _sha256(sequence)
            if _canonical_sha256_ref(
                metadata.get("sequence_sha256"),
                field="sequence_sha256",
            ) != observed_sequence_sha256:
                raise ValueError("input_inventory_sequence_sha256_mismatch")

            target_id = str(raw_candidate.get("target_id") or "").strip()
            if not target_id:
                raise ValueError("input_inventory_target_id_missing")
            record_token = hashlib.sha256(
                source_record_id.encode("utf-8")
            ).hexdigest()[:16]
            source_accession = (
                "upload-sha256:"
                + source_match.group("sha256").lower()
                + ":record-"
                + record_token
            )
            is_protein = sequence_kind == "protein"
            candidate = {
                "candidate_id": f"upload:{target_id}",
                "source_database": "User Upload",
                "source_accession": source_accession,
                "source_sequence_type": (
                    "protein" if is_protein else "user_provided"
                ),
                "record_role": "protein" if is_protein else "user_provided",
                "resolved_sequence_type": (
                    "user_provided_protein"
                    if is_protein
                    else "user_provided_sequence"
                ),
                "title": str(raw_candidate.get("name") or source_record_id),
                "sequence": sequence,
                "sequence_kind": sequence_kind,
                "sequence_length": len(sequence),
                "sequence_sha256": observed_sequence_sha256.split(":", 1)[1],
                "source_key": source_key,
                "source_record_id": source_record_id,
                "source_file_sha256": source_file_sha256,
                "source_size_bytes": source_size_bytes,
                "input_inventory_id": inventory_id,
                "input_inventory_sha256": inventory_sha256,
                "semantic_contract_ref": installed_contract_ref,
                "semantic_assignments_sha256": assignments_sha256,
                "semantic_assignment_id": metadata.get(
                    "semantic_assignment_id"
                ),
                "evidence_role": (
                    "protein_reference" if is_protein else "sequence_bearing"
                ),
                "verified_uploaded_input": True,
                "identity_warnings": [],
            }
            candidates.append(candidate)
            verified_sources[source_key] = {
                "source_key": source_key,
                "source_file_sha256": source_file_sha256,
                "source_size_bytes": source_size_bytes,
            }

    if not candidates:
        raise ValueError("input_inventory_has_no_uploaded_target_candidates")
    return candidates, {
        "schema_version": "uploaded_input_identity_source.v1",
        "path": _review_artifact_path(str(inventory_path)),
        "sha256": inventory_sha256,
        "inventory_id": inventory_id,
        "semantic_contract_ref": installed_contract_ref,
        "semantic_assignments_sha256": assignments_sha256,
        "sources": list(verified_sources.values()),
    }


def _result_paths(value: str | list[str]) -> list[str]:
    """Normalize one legacy result path or a repeatable CLI path list.

    ``resolve_multisource_identity`` historically accepted a single string, so
    a string must remain one path rather than being iterated character by
    character. Repeated references to the same file are ignored by resolved
    path while preserving the caller's first-seen order.
    """

    raw_paths: list[object]
    if isinstance(value, (str, os.PathLike)):
        raw_paths = [value]
    elif isinstance(value, list):
        raw_paths = list(value)
    else:
        raw_paths = []

    paths: list[str] = []
    seen: set[Path] = set()
    for raw_path in raw_paths:
        path = (
            os.fspath(raw_path).strip()
            if isinstance(raw_path, (str, os.PathLike))
            else ""
        )
        if not path:
            continue
        resolved = Path(path).resolve(strict=False)
        if resolved in seen:
            continue
        seen.add(resolved)
        paths.append(path)
    return paths


def _ena_target_provenance_error(
    payload: dict[str, Any],
    *,
    requested_target: str,
    requested_variant: str,
) -> str | None:
    """Reject an ENA artifact explicitly bound to a different target.

    Legacy accession-only artifacts may lack immutable target provenance; they
    remain usable because candidate-name eligibility still fails closed. When
    a producer does declare ``requested_target_raw``, however, every declared
    copy must agree with the resolver request. This prevents a stale recovery
    artifact from another target from entering a multi-artifact merge.
    """

    search_intent = payload.get("search_intent")
    declared: list[str] = []
    for value in (
        payload.get("requested_target_raw"),
        search_intent.get("requested_target_raw")
        if isinstance(search_intent, dict)
        else None,
    ):
        normalized = _normalize(value)
        if normalized and normalized not in declared:
            declared.append(normalized)
    if not declared:
        return None

    requested_accessions = [
        str(value or "").strip()
        for value in (payload.get("requested_accessions") or [])
        if str(value or "").strip()
    ]
    accession_only_labels = {
        _normalize(", ".join(requested_accessions)),
        _normalize(" ".join(requested_accessions)),
        *(_normalize(value) for value in requested_accessions),
    }
    asserted_targets = [
        value for value in declared if value not in accession_only_labels
    ]
    if not asserted_targets:
        return None

    allowed_targets = _target_terms(requested_target, requested_variant)
    mismatches: list[str] = []
    for value in asserted_targets:
        if value in allowed_targets:
            continue
        try:
            lexical_identity = _normalize(derive_target_intent(value).identity_term)
        except ValueError:
            lexical_identity = ""
        if lexical_identity not in allowed_targets:
            mismatches.append(value)
    if not mismatches:
        return None
    return (
        "ena_artifact_requested_target_mismatch: declared="
        f"{', '.join(mismatches)}; expected one of "
        f"{', '.join(sorted(allowed_targets))}"
    )


def _payload_explicit_requested_accessions(
    payload: Mapping[str, Any],
) -> list[str]:
    """Extract only accession constraints declared by the immutable query.

    ``requested_accessions`` is also populated for an agent-owned follow-up
    fetch.  Treating that field alone as user intent would let a recovery
    accession bypass the biological-name gate, defeating ranked recovery.  The
    bypass therefore requires the producer's raw target/search intent to carry
    the same explicitly labelled accession (or to be exactly an accession).
    """

    values = [
        str(value or "").strip()
        for value in (payload.get("requested_accessions") or [])
        if str(value or "").strip()
    ]
    if not values:
        return []
    raw_values = [
        payload.get("requested_target_raw"),
        (
            payload.get("search_intent", {}).get("requested_target_raw")
            if isinstance(payload.get("search_intent"), Mapping)
            else None
        ),
    ]
    for raw in raw_values:
        raw_text = str(raw or "").strip()
        if not raw_text:
            continue
        try:
            intent = derive_target_intent(raw_text)
        except ValueError:
            continue
        declared = {
            str(item).strip().casefold()
            for item in intent.accession_terms
            if str(item).strip()
        }
        if declared:
            return [
                value
                for value in values
                if value.casefold() in declared
            ]
        # A single requested accession may be used as a provenance-bound
        # relevance bypass only when the immutable raw target is itself that
        # accession.  Do not infer accession intent from a loose
        # digit-containing token: biological names such as ``GFP1``, ``p53``
        # and ``SpCas9`` are common targets and must not authorize an
        # unrelated accession carried by a follow-up payload.
        if len(values) == 1:
            stable_raw, versioned_raw = _accession_parts(raw_text)
            stable_value, versioned_value = _accession_parts(values[0])
            if (
                stable_raw
                and stable_value
                # Compare the immutable raw token itself, not merely its
                # stable accession portion.  ``M63501`` and ``M63501.1`` are
                # distinct user assertions; only an exact bare accession
                # match may authorize the payload value.
                and raw_text.casefold() == str(values[0]).casefold()
                and stable_raw.casefold() == stable_value.casefold()
                and (
                    versioned_raw is None
                    or versioned_value is None
                    or versioned_raw.casefold() == versioned_value.casefold()
                )
            ):
                return values
    return []


def _provider_observation(
    provider: str,
    payload: dict[str, Any],
    *,
    collection_key: str,
) -> dict[str, Any]:
    """Summarize source availability separately from a valid empty result."""

    raw_status = str(payload.get("status") or "unknown").strip().lower()
    bridge_status = str(payload.get("bridge_status") or "").strip().lower()
    records = payload.get(collection_key)
    collection_valid = isinstance(records, list)
    evidence_count = len(records) if collection_valid else 0
    unavailable_statuses = {"error", "sources_unavailable", "unavailable"}
    availability = (
        "unavailable"
        if raw_status in unavailable_statuses or bridge_status in unavailable_statuses
        else "invalid_artifact"
        if not collection_valid
        or raw_status in {"invalid_input", "unknown"}
        or bridge_status == "invalid_input"
        or (bridge_status == "matched" and evidence_count == 0)
        else "available"
        if raw_status in {"success", "partial", "matched", "no_match"}
        or bridge_status in {"matched", "no_match"}
        else "invalid_artifact"
    )
    # ENA can return a valid metadata record while every exact-sequence fetch
    # times out.  Treat that combination as provider unavailability, not as a
    # successful partial search with a missing accession.  Otherwise the
    # canonical resolver closes the phase with ``requires_input`` and asks the
    # user for an accession that is already present in the request.
    fetch_summary = payload.get("fetch_summary")
    error_type = payload.get("error_type")
    retryable = payload.get("retryable")
    if isinstance(fetch_summary, Mapping):
        requested = fetch_summary.get("requested")
        fetched = fetch_summary.get("fetched")
        failures = fetch_summary.get("failures")
        diagnostics = []
        if isinstance(failures, list):
            for failure in failures:
                if isinstance(failure, Mapping) and failure.get("stage") == "embl_and_fasta":
                    diagnostics.extend(
                        item
                        for item in (failure.get("embl"), failure.get("fasta"))
                        if isinstance(item, Mapping)
                    )
                elif isinstance(failure, Mapping) and failure.get("stage") == "fetch_limit":
                    # A fetch-limit marker describes records intentionally not
                    # attempted after the requested fetch budget; it is not a
                    # transport result and must not mask all attempted failures.
                    continue
                else:
                    diagnostics.append(failure)
        if (
            type(requested) is int
            and requested > 0
            and type(fetched) is int
            and fetched == 0
            and diagnostics
            and all(
                isinstance(failure, Mapping)
                and str(failure.get("error_type") or "").strip().lower()
                in {"network_timeout", "network_error", "rate_limited", "service_http_error"}
                for failure in diagnostics
            )
        ):
            availability = "unavailable"
            first_failure = diagnostics[0]
            error_type = str(first_failure.get("error_type") or "").strip() or None
            retryable = first_failure.get("retryable")
    return {
        "provider": provider,
        "status": raw_status,
        "bridge_status": bridge_status or None,
        "availability": availability,
        "evidence_count": evidence_count,
        "error_type": error_type,
        "retryable": retryable,
    }


def _ranked_ena_recovery(
    metadata_payload: dict[str, Any],
    fetched_payload: dict[str, Any],
    *,
    requested_target: str,
    requested_variant: str,
    max_attempts: int = 3,
) -> dict[str, Any] | None:
    """Return the next bounded ENA accession recovery, when provenance permits it.

    The resolver never relaxes identity eligibility. This helper only connects a
    rejected fetched accession to the still-untried order in the exact metadata
    search that produced it. Without target-bound metadata, recovery ownership
    remains with the user instead of starting a blind provider loop.
    """

    records = metadata_payload.get("records")
    fetched_records = fetched_payload.get("records")
    if not isinstance(records, list) or not isinstance(fetched_records, list):
        return None

    expected_targets = {
        _normalize(value)
        for value in (requested_target, requested_variant)
        if _normalize(value)
    }
    observed_targets = {
        _normalize(value)
        for value in (
            metadata_payload.get("requested_target_raw"),
            metadata_payload.get("identity_term"),
            metadata_payload.get("query"),
        )
        if _normalize(value)
    }
    if not expected_targets or not (expected_targets & observed_targets):
        return None

    def accession_key(value: object) -> str:
        stable, _versioned = _accession_parts(value)
        return str(stable or "").upper()

    attempted_accessions: list[str] = []
    attempted_keys: set[str] = set()
    for value in [
        *(fetched_payload.get("requested_accessions") or []),
        *(record.get("accession") for record in fetched_records if isinstance(record, dict)),
    ]:
        accession = str(value or "").strip()
        key = accession_key(accession)
        if accession and key and key not in attempted_keys:
            attempted_accessions.append(accession)
            attempted_keys.add(key)

    ranked_records: list[tuple[int, int, dict[str, Any]]] = []
    for position, record in enumerate(records, start=1):
        if not isinstance(record, dict) or not record.get("accession"):
            continue
        try:
            rank = int(record.get("metadata_rank") or position)
        except (TypeError, ValueError):
            rank = position
        ranked_records.append((rank, position, record))
    ranked_records.sort(key=lambda item: (item[0], item[1]))

    next_record = next(
        (
            record
            for _rank, _position, record in ranked_records
            if accession_key(record.get("accession")) not in attempted_keys
        ),
        None,
    )
    exhausted = len(attempted_accessions) >= max_attempts or next_record is None
    next_candidate = None
    if not exhausted and next_record is not None:
        next_candidate = {
            "accession": str(next_record.get("accession") or "").strip(),
            "metadata_rank": next_record.get("metadata_rank"),
            "title": next_record.get("title") or next_record.get("description"),
            "organism": next_record.get("organism"),
            "length": next_record.get("length") or next_record.get("base_count"),
        }

    return {
        "schema_version": "sequence_discovery_recovery.v1",
        "action": "fetch_next_ranked_metadata_accession",
        "provider": "EBI ENA",
        "attempted_accessions": attempted_accessions,
        "attempts_used": len(attempted_accessions),
        "max_attempts": max_attempts,
        "exhausted": exhausted,
        "next_candidate": next_candidate,
        "next_fetch_accessions": (
            [*attempted_accessions, next_candidate["accession"]]
            if next_candidate is not None
            else attempted_accessions
        ),
        "do_not_set_selected_accession": True,
    }


def _write_json(path: str, payload: dict[str, Any]) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_fasta(path: str, header: str, sequence: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    wrapped = "\n".join(sequence[i : i + 80] for i in range(0, len(sequence), 80))
    Path(path).write_text(f">{header}\n{wrapped}\n", encoding="utf-8")


def _sha256(sequence: str) -> str:
    canonical = normalize_sequence(sequence)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _file_sha256(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _review_artifact_path(path: str) -> str:
    """Use workspace-relative paths in live reviews; keep local test paths usable."""

    candidate = Path(path)
    workspace = Path("/home/user/bucket")
    if candidate.is_absolute():
        try:
            return candidate.relative_to(workspace).as_posix()
        except ValueError:
            return str(candidate)
    return candidate.as_posix()


def _is_dna(sequence: str) -> bool:
    clean = re.sub(r"\s+", "", str(sequence or "").upper())
    return bool(clean) and set(clean) <= DNA_ALPHABET


def _nucleotide_record_role(record: dict[str, Any]) -> str:
    """Return whether fetched bases are a feature or the complete record.

    New search artifacts state this explicitly.  A legacy ``cds_candidate``
    label is deliberately not promoted to a feature: without the parent record
    and a verifiable feature location it remains whole-record evidence.
    """

    explicit = str(record.get("record_role") or "").strip().lower()
    if explicit in {"feature", "whole_record", "user_provided"}:
        return explicit
    source_type = str(record.get("source_sequence_type") or "").strip().lower()
    if source_type in {
        "cds",
        "cds_candidate",
        "cds_feature",
        "mrna",
        "rna",
        "genomic_dna",
        "nucleotide",
    }:
        return "whole_record"
    return "unknown"


def _is_vector_like(candidate: dict[str, Any]) -> bool:
    derivation = candidate.get("derivation")
    if isinstance(derivation, dict) and derivation.get("kind") == "extract_feature":
        return False
    text = _candidate_text(candidate)
    return any(token in text for token in ("vector", "plasmid", "cloning vector"))


def _name_blob(candidate: dict[str, Any]) -> str:
    """Name/description text only (excludes organism) for look-alike detection."""
    fields = [
        candidate.get("title"),
        candidate.get("record_title"),
        candidate.get("gene"),
        candidate.get("product"),
        candidate.get("protein_name"),
        candidate.get("description"),
        candidate.get("entry_name"),
    ]
    return _normalize(" ".join(str(item) for item in fields if item))


def _candidate_name_values(candidate: dict[str, Any]) -> list[str]:
    """Return identity-bearing name fields, deliberately excluding organism."""

    return [
        value
        for raw_value in _candidate_raw_name_values(candidate)
        if (value := _normalize(raw_value))
    ]


def _candidate_raw_name_values(candidate: dict[str, Any]) -> list[str]:
    """Return unnormalized biological names so alias punctuation is retained."""

    scalar_fields = (
        "title",
        "record_title",
        "gene",
        "product",
        "protein_name",
        "description",
        "entry_name",
        "symbol",
        "protein_id",
        "feature_id",
    )
    values = [
        str(candidate.get(field))
        for field in scalar_fields
        if candidate.get(field)
    ]
    for field in ("gene_names", "aliases"):
        raw = candidate.get(field)
        if isinstance(raw, list):
            values.extend(str(item) for item in raw if item)
    return [value for value in values if value.strip()]


def _word_tokens(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", _normalize(value), flags=re.UNICODE))


def _contains_token_phrase(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    width = len(needle)
    return any(haystack[index : index + width] == needle for index in range(len(haystack) - width + 1))


def _target_intents(
    requested_target: str,
    requested_variant: str,
) -> list[Any]:
    intents: list[Any] = []
    observed: set[str] = set()
    for raw_value in (requested_variant, requested_target):
        normalized = _normalize(raw_value)
        if not normalized or normalized in observed:
            continue
        observed.add(normalized)
        try:
            intents.append(derive_target_intent(raw_value))
        except ValueError:
            continue
    return intents


def _exact_identifier_terms(
    requested_target: str,
    requested_variant: str,
) -> set[str]:
    terms: set[str] = set()
    for intent in _target_intents(requested_target, requested_variant):
        gene_hint = _normalize(intent.gene_hint)
        identity_tokens = {
            token
            for token in _word_tokens(intent.identity_term)
            if token not in _GENERIC_TARGET_TOKENS
        }
        if gene_hint and identity_tokens == {gene_hint}:
            terms.add(gene_hint)
    return terms


def _provider_reports_exact_match(candidate: dict[str, Any]) -> bool:
    evidence = candidate.get("match_evidence")
    return isinstance(evidence, list) and bool(
        _EXACT_PROVIDER_MATCH_EVIDENCE
        & {str(item).strip() for item in evidence if str(item).strip()}
    )


def _verified_upload_molecule_label(candidate: dict[str, Any]) -> str:
    """A typed molecule suffix in an uploaded display label is not a variant.

    This is a closed full-label transform, never substring/provider matching.
    Only the validated inventory loader can supply this upload provenance.
    Keep the original title, bytes and all fragment/fusion/organism filters.
    """
    kind = candidate.get("sequence_kind")
    if (
        candidate.get("verified_uploaded_input") is not True
        or candidate.get("source_database") != "User Upload"
        or kind not in {"dna", "protein"}
        or any(not re.fullmatch(r"sha256:[0-9a-f]{64}", str(candidate.get(field) or "")) for field in (
            "input_inventory_sha256", "source_file_sha256", "semantic_assignments_sha256",
        ))
    ):
        return ""
    match = re.fullmatch(r"(.+?)\s+(DNA|protein)", str(candidate.get("title") or "").strip(), flags=re.IGNORECASE)
    return _normalize(match[1]) if match and match[2].casefold() == kind else ""


def _candidate_has_exact_target_evidence(
    candidate: dict[str, Any],
    *,
    requested_target: str,
    requested_variant: str,
) -> bool:
    """Return exact identity evidence bound to a candidate name field.

    Exactness is field based, not a substring score. This keeps a result whose
    gene field is ``TP53`` while excluding a result that merely mentions TP53
    inside the name of another gene, and it allows legitimate exact names such
    as ``insulin-like growth factor 1``. Provider match evidence is preserved
    and ranked separately; it cannot validate an artifact against a different
    resolver request by itself.
    """

    names = set(_candidate_name_values(candidate))
    exact_terms = _target_terms(requested_target, requested_variant)
    if names & exact_terms:
        return True
    if (uploaded_label := _verified_upload_molecule_label(candidate)) and uploaded_label in exact_terms:
        return True

    # Compact biological identifiers are often supplied as an explicit short
    # name in parentheses/brackets rather than as a separate provider alias
    # field. Accept only an exact, standalone bracketed identifier. In
    # particular, a token merely embedded in another gene name (TP53TG3) or
    # coupled to a fusion suffix is not an alias for the requested identifier.
    identifier_terms = _exact_identifier_terms(requested_target, requested_variant)
    if not identifier_terms:
        return False
    fusion_marker = re.compile(
        r"\b(?:chimera|chimeric|fusion|hybrid|tandem)\b",
        flags=re.IGNORECASE,
    )
    bracketed_alias = re.compile(
        r"(?:\((?P<parenthetical>[^\[\]()]{1,64})\)"
        r"|\[(?P<bracketed>[^\[\]()]{1,64})\])"
    )
    raw_names = _candidate_raw_name_values(candidate)
    if any(fusion_marker.search(raw_name) for raw_name in raw_names):
        return False
    for raw_name in raw_names:
        for match in bracketed_alias.finditer(raw_name):
            alias = (match.group("parenthetical") or match.group("bracketed")).strip()
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,31}", alias):
                continue
            if _normalize(alias) not in identifier_terms:
                continue
            before = raw_name[: match.start()].rstrip()
            after = raw_name[match.end() :].lstrip()
            if (before and before[-1] in "-‐‑‒–—/:+") or (
                after and after[0] in "-‐‑‒–—/:+"
            ):
                continue
            return True
    return False


def _candidate_supports_requested_target(
    candidate: dict[str, Any],
    *,
    requested_target: str,
    requested_variant: str,
) -> bool:
    """Require positive target evidence in a biological name/alias field.

    The search pool size and organism text are never identity evidence.  Exact
    phrases/aliases pass.  Otherwise every distinctive token in a requested
    term must occur in a name field; a generic multi-word request must match all
    of its tokens so "enzyme B" cannot satisfy "target enzyme A".
    """

    name_values = _candidate_name_values(candidate)
    if not name_values:
        return False
    if _candidate_has_exact_target_evidence(
        candidate,
        requested_target=requested_target,
        requested_variant=requested_variant,
    ):
        return True
    name_token_sets = [set(_word_tokens(value)) for value in name_values]
    name_phrases = [_word_tokens(value) for value in name_values]
    exact_identifier_terms = _exact_identifier_terms(
        requested_target,
        requested_variant,
    )
    # A compact gene/identifier request must equal an identity-bearing field.
    # Mentioning TP53 inside TP53TG3 (or a descriptive title) is insufficient.
    if exact_identifier_terms:
        return False

    for term in _target_terms(requested_target, requested_variant):
        term_tokens = _word_tokens(term)
        if not term_tokens:
            continue
        if any(_contains_token_phrase(tokens, term_tokens) for tokens in name_phrases):
            return True

        distinctive = {
            token
            for token in term_tokens
            if token not in _GENERIC_TARGET_TOKENS
            and (len(token) > 1 or token.isdigit())
        }
        required = distinctive or set(term_tokens)
        if any(required <= tokens for tokens in name_token_sets):
            return True
    return False


def _requested_strict_organisms(
    requested_target: str,
    requested_variant: str,
) -> set[str]:
    organisms: set[str] = set()
    for intent in _target_intents(requested_target, requested_variant):
        organism = str(intent.organism_term or "").strip()
        if re.fullmatch(r"[A-Z][A-Za-z.-]+\s+[a-z][A-Za-z.-]+", organism):
            organisms.add(_normalize(organism))
    return organisms


def _candidate_has_requested_organism_mismatch(
    candidate: dict[str, Any],
    *,
    requested_target: str,
    requested_variant: str,
) -> bool:
    requested = _requested_strict_organisms(requested_target, requested_variant)
    observed = _normalize(candidate.get("organism"))
    if not requested or not observed:
        return False
    if observed in {
        "artificial sequence",
        "synthetic construct",
        "unknown",
        "unidentified",
    }:
        return False
    return not any(
        expected == observed or expected in observed or observed in expected
        for expected in requested
    )


def _target_relevance_bypass(
    candidate: dict[str, Any],
    *,
    requested_target: str,
    requested_variant: str,
    selected_accession: str,
    selected_candidate_id: str,
) -> bool:
    """An exact identifier selection does not depend on free-text relevance."""

    if selected_candidate_id and _candidate_id_equivalent(
        selected_candidate_id, candidate.get("candidate_id")
    ):
        return True
    if selected_accession and _accession_matches(candidate, selected_accession):
        return True
    return any(
        _accession_matches(candidate, value)
        for value in (requested_variant, requested_target)
        if str(value or "").strip()
    )


def _is_hash_bound_uploaded_candidate(candidate: dict[str, Any]) -> bool:
    """Three independent content-addressed markers from the upload builder.

    All three are required together so a public record cannot spoof upload
    authority by forging a single field.
    """

    return (
        str(candidate.get("candidate_id") or "").startswith("upload:")
        and candidate.get("source_database") == "User Upload"
        and str(candidate.get("source_accession") or "").startswith("upload-sha256:")
    )


def _uploaded_target_relevance_bypass(
    candidate: dict[str, Any],
    *,
    requested_target: str,
    requested_variant: str,
) -> bool:
    """A hash-bound user-uploaded target is its own relevance authority.

    The record only becomes a ``User Upload`` candidate because uploaded-input
    inspection semantically classified it ``TARGET_SEQUENCE`` and bound it by
    content hash. The public-search name gate requires *every* requested token
    to occur in the candidate name, which wrongly disqualifies an explicitly
    uploaded record when the model restated the target more verbosely than the
    record's clean name (for example candidate "YFP" against requested "S4 YFP
    coding insert (full record)").

    For an explicit upload the direction is reversed: the request need only
    *refer to* this record's own identity. We accept the bypass when at least
    one distinctive (non-generic) token of the candidate's biological name also
    appears among the requested terms. That admits a verbose restatement of the
    same target while still rejecting an unrelated upload carried across a
    target boundary (candidate "mCherry" against requested "Renilla luciferase"
    shares no distinctive token, so it stays disqualified). This only skips the
    *name* gate: the structural safety gates (vector/plasmid, whole-record,
    missing-sequence, organism mismatch, integrity) run earlier and still
    disqualify an unsafe upload.
    """

    if not _is_hash_bound_uploaded_candidate(candidate):
        return False
    request_tokens: set[str] = set()
    for term in _target_terms(requested_target, requested_variant):
        request_tokens.update(_word_tokens(term))
    if not request_tokens:
        return False
    for value in _candidate_name_values(candidate):
        distinctive = {
            token
            for token in _word_tokens(value)
            if token not in _GENERIC_TARGET_TOKENS
            and (len(token) > 1 or token.isdigit())
        }
        if distinctive & request_tokens:
            return True
    return False


def _requested_accession_relevance_bypass(
    candidate: dict[str, Any],
    requested_accessions: list[str] | tuple[str, ...] | set[str],
) -> bool:
    """Allow a provenance-bound exact accession through the name gate.

    Discovery requests may carry an immutable accession in the ENA producer
    artifact while the biological name in the fetched record is a historical
    synonym (for example ``mCherry`` recorded as ``monomeric red fluorescent
    protein``).  The accession is sufficient *only* when the artifact declares
    exactly one requested accession and this candidate is a sequence-bearing
    record with a verifiable sequence hash.  Structural safety gates remain
    outside this helper and still reject vectors, partial/pseudo features,
    whole-record-only evidence, and integrity failures.
    """

    values = [
        str(value or "").strip()
        for value in requested_accessions
        if str(value or "").strip()
    ]
    if len({value.casefold() for value in values}) != 1:
        return False
    if candidate.get("evidence_role") != "sequence_bearing":
        return False
    if not _candidate_sequence_sha256(candidate):
        return False
    return _accession_matches(candidate, values[0])


def _length_kind(candidate: dict[str, Any]) -> str:
    """Which measure a candidate's length is in, so protein (aa) and nucleotide
    (bp) references are never compared against each other."""
    stype = _normalize(candidate.get("source_sequence_type"))
    if stype == "protein" or candidate.get("source_database") == "UniProt":
        return "protein"
    return "nucleotide"


def _name_disqualify_reason(candidate: dict[str, Any]) -> str:
    """Name/type-based exclusion, independent of length (so it can be applied
    before the full-length reference is computed)."""
    name = _name_blob(candidate)
    stype = _normalize(candidate.get("source_sequence_type"))
    if candidate.get("source_artifact_conflict"):
        return "conflicting_duplicate_source_artifact"
    if candidate.get("variant_derivation_required"):
        return "requested_variant_requires_explicit_derivation"
    if candidate.get("feature_pseudo"):
        return "pseudo_cds_feature"
    if candidate.get("feature_partial"):
        return "partial_cds_feature"
    if "fragment" in name:
        return "fragment_record"
    if "partial" in name or "partial" in stype:
        return "partial_cds"
    integrity_reason = _sequence_integrity_disqualify_reason(candidate)
    if integrity_reason:
        return integrity_reason
    return ""


def _dedupe_source_candidates(
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collapse identical source rows and fail closed on conflicting bytes."""

    deduped: list[dict[str, Any]] = []
    index_by_id: dict[str, int] = {}

    def richness(candidate: dict[str, Any]) -> tuple[int, int, int]:
        return (
            1 if _candidate_sequence_sha256(candidate) else 0,
            1 if candidate.get("evidence_role") == "sequence_bearing" else 0,
            sum(
                1
                for field in ("feature_id", "feature_location", "gene", "product")
                if candidate.get(field)
            ),
        )

    for candidate in candidates:
        candidate_id = str(candidate.get("candidate_id") or "").strip()
        if not candidate_id or candidate_id not in index_by_id:
            index_by_id[candidate_id] = len(deduped)
            deduped.append(candidate)
            continue

        position = index_by_id[candidate_id]
        existing = deduped[position]
        existing_hash = _candidate_sequence_sha256(existing)
        candidate_hash = _candidate_sequence_sha256(candidate)
        if existing_hash and candidate_hash and existing_hash != candidate_hash:
            selected = max((existing, candidate), key=richness)
            selected["source_artifact_conflict"] = True
            selected["source_artifact_conflict_hashes"] = sorted(
                {existing_hash, candidate_hash}
            )
            selected["identity_warnings"] = list(
                dict.fromkeys(
                    [
                        *(existing.get("identity_warnings") or []),
                        *(candidate.get("identity_warnings") or []),
                        "conflicting_duplicate_source_artifact",
                    ]
                )
            )
            deduped[position] = selected
            continue

        selected = max((existing, candidate), key=richness)
        selected["identity_warnings"] = list(
            dict.fromkeys(
                [
                    *(existing.get("identity_warnings") or []),
                    *(candidate.get("identity_warnings") or []),
                ]
            )
        )
        deduped[position] = selected
    return deduped


def _translate_complete_cds(sequence: str, transl_table: int | None) -> str:
    """Translate a complete CDS for deterministic integrity/reference checks."""

    dna = normalize_sequence(sequence)
    table = transl_table or 1
    if table not in _SUPPORTED_TRANSLATION_TABLES:
        raise ValueError(f"unsupported_translation_table:{table}")
    if not dna or set(dna) - DNA_ALPHABET:
        raise ValueError("invalid_dna_alphabet")
    if "N" in dna:
        raise ValueError("ambiguous_nucleotide_sequence")
    if len(dna) % 3:
        raise ValueError("cds_length_not_multiple_of_three")
    protein = "".join(
        _STANDARD_CODON_TABLE[dna[index : index + 3]]
        for index in range(0, len(dna), 3)
    )
    if protein and dna[:3] in _START_CODONS[table]:
        protein = "M" + protein[1:]
    if "*" in protein[:-1]:
        raise ValueError("cds_contains_internal_stop")
    return protein[:-1] if protein.endswith("*") else protein


def _sequence_integrity_disqualify_reason(candidate: dict[str, Any]) -> str:
    sequence = normalize_sequence(str(candidate.get("sequence") or ""))
    if not sequence:
        return ""
    if candidate.get("evidence_role") == "sequence_bearing":
        if candidate.get("codon_start") in {2, 3}:
            return "partial_cds_codon_start"
        try:
            _translate_complete_cds(sequence, candidate.get("transl_table"))
        except ValueError as exc:
            return str(exc)
    elif candidate.get("source_sequence_type") == "protein":
        if set(sequence) - PROTEIN_ALPHABET:
            return "invalid_protein_alphabet"
        if "*" in sequence[:-1]:
            return "protein_contains_internal_stop"
    return ""


def _translated_sequence_bearing_cds(candidate: dict[str, Any]) -> str:
    """Return a verified CDS translation for structural comparison."""

    if candidate.get("evidence_role") != "sequence_bearing":
        return ""
    try:
        return _translate_complete_cds(
            str(candidate.get("sequence") or ""),
            candidate.get("transl_table"),
        )
    except ValueError:
        return ""


def _apply_translation_consensus_gate(candidates: list[dict[str, Any]]) -> None:
    """Reject a long CDS that strictly contains an independently backed core.

    Only candidates that already passed name, vector, partial, and sequence
    integrity checks contribute evidence.  Two records with the same stable
    accession never count as independent support, even if duplicated across
    source artifacts.
    """

    clean = [
        candidate
        for candidate in candidates
        if not candidate.get("disqualification_reason")
        and candidate.get("evidence_role") == "sequence_bearing"
    ]
    translations = {
        id(candidate): _translated_sequence_bearing_cds(candidate)
        for candidate in clean
    }
    accessions_by_translation: dict[str, set[str]] = {}
    for candidate in clean:
        protein = translations[id(candidate)]
        stable_accession, _ = _accession_parts(candidate.get("source_accession"))
        if protein and stable_accession:
            accessions_by_translation.setdefault(protein, set()).add(
                stable_accession.upper()
            )

    consensus = [
        (protein, accessions)
        for protein, accessions in accessions_by_translation.items()
        if len(accessions) >= _TRANSLATION_CONSENSUS_MIN_ACCESSIONS
    ]
    for candidate in clean:
        observed = translations[id(candidate)]
        matches: list[tuple[str, set[str]]] = []
        for core, supporting_accessions in consensus:
            extra = len(observed) - len(core)
            significantly_longer = (
                extra >= _TRANSLATION_SUPERSEQUENCE_MIN_EXTRA_AA
                and len(observed) * _TRANSLATION_SUPERSEQUENCE_RATIO_DEN
                >= len(core) * _TRANSLATION_SUPERSEQUENCE_RATIO_NUM
            )
            if core != observed and significantly_longer and core in observed:
                matches.append((core, supporting_accessions))
        if not matches:
            continue

        core, supporting_accessions = max(
            matches,
            key=lambda item: (len(item[0]), len(item[1])),
        )
        candidate["disqualification_reason"] = (
            "fusion_like_translation_supersequence_of_consensus"
        )
        candidate["translation_gate_evidence"] = {
            "candidate_translation_length": len(observed),
            "consensus_translation_length": len(core),
            "extra_residues": len(observed) - len(core),
            "supporting_accessions": sorted(supporting_accessions),
        }


def _apply_relevance_filter(
    candidates: list[dict[str, Any]],
    *,
    requested_target: str,
    requested_variant: str,
    selected_accession: str = "",
    selected_candidate_id: str = "",
    requested_accessions: list[str] | tuple[str, ...] | set[str] = (),
) -> None:
    """Tag each candidate with `eligible` / `disqualification_reason` in place.

    Passes: (1) name/type exclusions + vector/plasmid exclusion; (2) a per
    length-kind reference computed as the MEDIAN of name-clean candidate lengths;
    (3) too-short exclusion vs that reference. The reference is a MEDIAN, not the
    pool MAX, so a single outlier — a 38 kb expression vector, or a large
    same-name-matching but wrong-class protein — cannot inflate the "family
    length" and wrongly disqualify every genuine, correctly-sized family member.
    Disqualified candidates are kept in the report (flagged) but excluded from
    selection."""
    for candidate in candidates:
        reason = _name_disqualify_reason(candidate)
        exact_target_evidence = _candidate_has_exact_target_evidence(
            candidate,
            requested_target=requested_target,
            requested_variant=requested_variant,
        )
        # A "-like" annotation is only a family-lookalike warning when the
        # requested identity is not itself bound exactly. IGF1, KLF4, TLR4 and
        # many other legitimate identities have "-like" in their canonical
        # protein names.
        if not reason and _LIKE_RE.search(_name_blob(candidate)) and not exact_target_evidence:
            reason = "family_lookalike_like_name"
        if (
            not reason
            and _candidate_has_requested_organism_mismatch(
                candidate,
                requested_target=requested_target,
                requested_variant=requested_variant,
            )
        ):
            reason = "requested_organism_mismatch"
        # A cloning/expression vector or plasmid backbone is never a single
        # insert-only target gene; drop it so it neither poisons the reference
        # length nor gets auto-selected as the "best sequence-bearing" record.
        if not reason and _is_vector_like(candidate):
            reason = "vector_or_plasmid_record"
        # Whole nucleotide records without a reproducible CDS feature remain
        # provenance evidence only. Apparent ORF length or a "complete cds"
        # title cannot make the whole accession approval-ready.
        if not reason and candidate.get("evidence_role") == "whole_record":
            reason = "whole_record_requires_cds_extraction"
        if not reason and not _candidate_sequence_sha256(candidate):
            reason = "candidate_sequence_missing"
        if (
            not reason
            and not _uploaded_target_relevance_bypass(
                candidate,
                requested_target=requested_target,
                requested_variant=requested_variant,
            )
            and not _target_relevance_bypass(
                candidate,
                requested_target=requested_target,
                requested_variant=requested_variant,
                selected_accession=selected_accession,
                selected_candidate_id=selected_candidate_id,
            )
            and not _requested_accession_relevance_bypass(
                candidate,
                requested_accessions,
            )
            and not _candidate_supports_requested_target(
                candidate,
                requested_target=requested_target,
                requested_variant=requested_variant,
            )
        ):
            reason = "requested_target_not_supported_by_candidate_names"
        candidate["disqualification_reason"] = reason

    # Bind exact CDS/protein translations before length-family filtering.
    # Historical INSDC annotations can call a now-characterized protein
    # "hypothetical"; exact cross-source sequence evidence restores that CDS
    # without relying on its stale name. The same linkage protects a genuine
    # short precursor (for example insulin) from a family-median heuristic.
    supported_proteins = [
        candidate
        for candidate in candidates
        if not candidate.get("disqualification_reason")
        and candidate.get("source_sequence_type") == "protein"
        and _candidate_supports_requested_target(
            candidate,
            requested_target=requested_target,
            requested_variant=requested_variant,
        )
        and normalize_sequence(str(candidate.get("sequence") or "")).rstrip("*")
    ]
    for candidate in candidates:
        if (
            candidate.get("disqualification_reason")
            not in {"", "requested_target_not_supported_by_candidate_names"}
            or candidate.get("evidence_role") != "sequence_bearing"
        ):
            continue
        translated = _translated_sequence_bearing_cds(candidate)
        if not translated:
            continue
        matches = [
            protein
            for protein in supported_proteins
            if normalize_sequence(str(protein.get("sequence") or "")).rstrip("*")
            == translated
        ]
        if not matches:
            continue
        reference = max(matches, key=lambda item: int(item.get("score") or 0))
        candidate["disqualification_reason"] = ""
        candidate["identity_linkage"] = {
            "kind": "exact_cds_translation_match",
            "protein_source_database": reference.get("source_database"),
            "protein_source_accession": reference.get("source_accession"),
            "protein_sequence_sha256": _candidate_sequence_sha256(reference),
        }
        reference["identity_linkage"] = {
            "kind": "exact_protein_translation_match",
            "nucleotide_source_database": candidate.get("source_database"),
            "nucleotide_source_accession": candidate.get("source_accession"),
            "nucleotide_sequence_sha256": _candidate_sequence_sha256(candidate),
        }

    # Apply the structural fusion/extension gate before family-length
    # statistics so a long construct cannot skew the median reference.
    _apply_translation_consensus_gate(candidates)

    lengths_by_kind: dict[str, list[int]] = {}
    for candidate in candidates:
        if candidate.get("disqualification_reason"):
            continue
        kind = _length_kind(candidate)
        length = int(candidate.get("sequence_length") or 0)
        if length > 0:
            lengths_by_kind.setdefault(kind, []).append(length)
    reference_length = {
        kind: int(statistics.median(lengths))
        for kind, lengths in lengths_by_kind.items()
        if lengths
    }

    for candidate in candidates:
        if candidate.get("disqualification_reason"):
            candidate["eligible"] = False
            continue
        kind = _length_kind(candidate)
        length = int(candidate.get("sequence_length") or 0)
        ref = reference_length.get(kind, 0)
        exact_identity_evidence = _candidate_has_exact_target_evidence(
            candidate,
            requested_target=requested_target,
            requested_variant=requested_variant,
        )
        exact_translation_evidence = bool(candidate.get("identity_linkage"))
        if (
            ref
            and length
            and length < _SHORT_LENGTH_RATIO * ref
            and not exact_identity_evidence
            and not exact_translation_evidence
        ):
            candidate["disqualification_reason"] = (
                f"too_short_vs_family_median:{length}<{int(_SHORT_LENGTH_RATIO * ref)}"
            )
            candidate["eligible"] = False
        else:
            candidate["eligible"] = True


def _candidate_text(candidate: dict[str, Any]) -> str:
    fields = [
        candidate.get("source_accession"),
        candidate.get("title"),
        candidate.get("protein_name"),
        candidate.get("organism"),
        candidate.get("entry_name"),
        candidate.get("symbol"),
        candidate.get("description"),
        candidate.get("gene"),
        candidate.get("product"),
        candidate.get("protein_id"),
        candidate.get("feature_id"),
        " ".join(candidate.get("gene_names") or []),
        " ".join(candidate.get("aliases") or []),
    ]
    return _normalize(" ".join(str(item) for item in fields if item))


def _target_terms(requested_target: str, requested_variant: str) -> set[str]:
    terms = {_normalize(requested_target), _normalize(requested_variant)}
    for intent in _target_intents(requested_target, requested_variant):
        terms.add(_normalize(intent.identity_term))
        if intent.gene_hint:
            terms.add(_normalize(intent.gene_hint))
        terms.update(_normalize(term) for term in intent.discovery_terms)
    return {term for term in terms if term}


def _brief(candidate: dict[str, Any]) -> dict[str, Any]:
    sequence_sha256 = candidate.get("sequence_sha256") or (
        _sha256(str(candidate.get("sequence") or ""))
        if candidate.get("sequence")
        else None
    )
    row = {
        "candidate_id": candidate.get("candidate_id"),
        "resolver_candidate_id": candidate.get("candidate_id"),
        "source_database": candidate.get("source_database"),
        "source_accession": candidate.get("source_accession"),
        "source_sequence_type": candidate.get("source_sequence_type"),
        "record_role": candidate.get("record_role"),
        "resolved_sequence_type": candidate.get("resolved_sequence_type"),
        "sequence_kind": candidate.get("sequence_kind"),
        "evidence_role": candidate.get("evidence_role"),
        "title": candidate.get("title") or candidate.get("protein_name") or candidate.get("description"),
        "organism": candidate.get("organism"),
        "sequence_length": candidate.get("sequence_length"),
        "sequence_sha256": sequence_sha256,
        "feature_id": candidate.get("feature_id"),
        "feature_location": candidate.get("feature_location"),
        "feature_strand": candidate.get("feature_strand"),
        "gene": candidate.get("gene"),
        "product": candidate.get("product"),
        "protein_id": candidate.get("protein_id"),
        "codon_start": candidate.get("codon_start"),
        "transl_table": candidate.get("transl_table"),
        "partial": candidate.get("feature_partial"),
        "planned_mutations": candidate.get("planned_mutations") or [],
        "authoritative_nucleotide_crossrefs": candidate.get("embl_ids") or [],
        "has_sequence": bool(candidate.get("sequence")),
        "match_score": candidate.get("match_score"),
        "match_evidence": candidate.get("match_evidence") or [],
        "score": candidate.get("score"),
        "eligible": candidate.get("eligible", True),
        "disqualification_reason": candidate.get("disqualification_reason") or None,
        "translation_gate_evidence": candidate.get("translation_gate_evidence"),
        "identity_linkage": candidate.get("identity_linkage"),
        "source_key": candidate.get("source_key"),
        "source_record_id": candidate.get("source_record_id"),
        "source_file_sha256": candidate.get("source_file_sha256"),
        "source_size_bytes": candidate.get("source_size_bytes"),
        "input_inventory_id": candidate.get("input_inventory_id"),
        "input_inventory_sha256": candidate.get("input_inventory_sha256"),
        "semantic_contract_ref": candidate.get("semantic_contract_ref"),
        "semantic_assignments_sha256": candidate.get(
            "semantic_assignments_sha256"
        ),
        "semantic_assignment_id": candidate.get("semantic_assignment_id"),
        "verified_uploaded_input": candidate.get("verified_uploaded_input")
        is True,
    }
    row["requested_target"] = candidate.get("requested_target")
    row_id = _candidate_row_id(row)
    if row_id:
        row["candidate_row_id"] = row_id
    return row


def _from_uniprot(
    data: dict[str, Any],
    *,
    requested_target: str,
    requested_variant: str,
) -> list[dict[str, Any]]:
    records = data.get("results") or []
    candidates: list[dict[str, Any]] = []
    for record in records:
        accession = str(record.get("accession") or "")
        sequence = normalize_sequence(str(record.get("sequence") or ""))
        identity_warnings: list[str] = []
        resolved_type = "protein_reference"
        planned_mutations: list[str] = []
        variant_derivation_required = False

        # Variant derivation must arrive as explicit provider/tool evidence.
        # The resolver never infers target-specific mutations from a built-in
        # name or accession table.
        planned_mutations = [
            str(item).strip()
            for item in (record.get("planned_mutations") or [])
            if str(item).strip()
        ]
        variant_derivation_required = bool(
            record.get("variant_derivation_required") or planned_mutations
        )
        if variant_derivation_required:
            identity_warnings.append(
                "engineered_variant_requires_explicit_versioned_derivation"
            )

        candidate = {
            "candidate_id": f"uniprot:{accession or 'unknown'}",
            "source_database": "UniProt",
            "source_accession": accession,
            "source_sequence_type": "protein",
            "resolved_sequence_type": resolved_type,
            "protein_name": record.get("protein_name"),
            "entry_name": record.get("entry_name"),
            "organism": record.get("organism"),
            "gene_names": record.get("gene_names") or [],
            "aliases": record.get("aliases") or [],
            "embl_ids": [
                str(item).strip()
                for item in (record.get("embl_ids") or [])
                if str(item).strip()
            ],
            "match_score": record.get("match_score"),
            "match_evidence": [
                str(item).strip()
                for item in (record.get("match_evidence") or [])
                if str(item).strip()
            ],
            "sequence": sequence,
            "sequence_length": len(sequence),
            "sequence_sha256": _sha256(sequence) if sequence else None,
            "planned_mutations": planned_mutations,
            "variant_derivation_required": variant_derivation_required,
            "identity_warnings": identity_warnings,
            "evidence_role": "protein_reference",
        }
        candidates.append(candidate)
    return candidates


def _from_ncbi_gene(data: dict[str, Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for record in data.get("records") or []:
        gene_id = str(record.get("gene_id") or "")
        candidates.append({
            "candidate_id": f"ncbi_gene:{gene_id or 'unknown'}",
            "source_database": "NCBI Gene",
            "source_accession": gene_id,
            "source_sequence_type": "gene_record",
            "resolved_sequence_type": "gene_level_identity",
            "symbol": record.get("symbol"),
            "description": record.get("description"),
            "organism": record.get("organism"),
            "aliases": record.get("aliases") or [],
            "sequence": "",
            "sequence_length": 0,
            "evidence_role": "gene_level_identity",
        })
    return candidates


def _feature_int(feature: dict[str, Any], key: str) -> int | None:
    value = feature.get(key)
    if value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _annotated_cds_candidates(
    record: dict[str, Any],
    *,
    accession: str,
    source_database: str,
    parent_sequence: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract every verifiable CDS feature from one whole accession record."""

    candidates: list[dict[str, Any]] = []
    errors: list[str] = []
    parent_length = len(parent_sequence)
    parent_sha256 = _sha256(parent_sequence)
    raw_features = record.get("cds_features")
    if not isinstance(raw_features, list):
        return candidates, errors

    for index, raw_feature in enumerate(raw_features, start=1):
        if not isinstance(raw_feature, dict):
            errors.append(f"cds_feature_{index}:not_an_object")
            continue
        if str(raw_feature.get("feature_type") or "").strip().upper() != "CDS":
            errors.append(f"cds_feature_{index}:wrong_feature_type")
            continue
        location = str(raw_feature.get("location") or "").strip()
        if not location:
            errors.append(f"cds_feature_{index}:missing_location")
            continue
        try:
            extracted = extract_insdc_location(parent_sequence, location)
        except Exception as exc:
            errors.append(f"cds_feature_{index}:invalid_location:{exc}")
            continue
        inferred_strand = -1 if location.lower().startswith("complement(") else 1
        declared_strand = raw_feature.get("strand")
        if declared_strand not in (None, "", inferred_strand):
            errors.append(f"cds_feature_{index}:strand_location_mismatch")
            continue
        codon_start = _feature_int(raw_feature, "codon_start")
        transl_table = _feature_int(raw_feature, "transl_table")
        if codon_start not in (None, 1, 2, 3):
            errors.append(f"cds_feature_{index}:invalid_codon_start")
            continue
        partial = bool(raw_feature.get("partial")) or "<" in location or ">" in location
        pseudo = bool(raw_feature.get("pseudo"))
        gene = str(raw_feature.get("gene") or "").strip()
        product = str(raw_feature.get("product") or "").strip()
        protein_id = str(raw_feature.get("protein_id") or "").strip()
        feature_id = str(raw_feature.get("feature_id") or f"{accession}:CDS:{index}")
        identity_warnings: list[str] = []
        if partial or codon_start in {2, 3}:
            identity_warnings.append("partial_cds_feature_not_design_ready")
        if pseudo:
            identity_warnings.append("pseudo_cds_feature_not_design_ready")
        derivation: dict[str, Any] = {
            "kind": "extract_feature",
            "parent_length": parent_length,
            "parent_sha256": parent_sha256,
            "location": location,
            "strand": inferred_strand,
            "transl_table": transl_table,
            "codon_start": codon_start,
        }
        candidates.append(
            {
                "candidate_id": f"{source_database.lower().replace(' ', '_')}:{feature_id}",
                "source_database": source_database,
                "source_accession": accession,
                "source_sequence_type": "cds_partial" if partial else "cds_feature",
                # The accession is a whole record; the selected sequence is an
                # explicitly derived feature within it.
                "record_role": "whole_record",
                "feature_role": "cds",
                "feature_id": feature_id,
                "feature_location": location,
                "feature_strand": inferred_strand,
                "gene": gene or None,
                "product": product or None,
                "protein_id": protein_id or None,
                "codon_start": codon_start,
                "transl_table": transl_table,
                "feature_partial": partial or codon_start in {2, 3},
                "feature_pseudo": pseudo,
                "resolved_sequence_type": "extracted_cds_feature",
                "title": product or gene or record.get("title"),
                "record_title": record.get("title"),
                "organism": record.get("organism"),
                "sequence": extracted,
                "sequence_length": len(extracted),
                "sequence_sha256": _sha256(extracted),
                "evidence_role": "sequence_bearing",
                "derivation": derivation,
                "identity_warnings": identity_warnings,
            }
        )
    return candidates, errors


def _from_ncbi_nucleotide(data: dict[str, Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for record in data.get("records") or []:
        accession = str(
            record.get("accession_version")
            or record.get("accession")
            or record.get("nuccore_id")
            or ""
        )
        sequence = normalize_sequence(str(record.get("sequence") or ""))
        source_type = record.get("source_sequence_type") or "unknown"
        record_role = _nucleotide_record_role(record)
        has_dna = bool(sequence and _is_dna(sequence))
        source_database = str(record.get("source_database") or "NCBI Nucleotide")

        # Fresh search artifacts contain the whole record plus authoritative
        # CDS feature locations.  Expand every verifiable feature into its own
        # candidate instead of selecting by title text.
        if has_dna and record_role == "whole_record":
            feature_candidates, feature_errors = _annotated_cds_candidates(
                record,
                accession=accession,
                source_database=source_database,
                parent_sequence=sequence,
            )
            if feature_candidates:
                candidates.extend(feature_candidates)
                continue
        else:
            feature_errors = []

        # A pre-extracted legacy feature is not trusted merely because it says
        # cds_candidate/record_role=feature.  It must carry a parent sequence and
        # a location that reproduces the selected bases.
        legacy_derivation = record.get("derivation")
        parent_sequence = normalize_sequence(str(record.get("parent_sequence") or ""))
        if has_dna and record_role == "feature" and isinstance(legacy_derivation, dict):
            location = str(legacy_derivation.get("location") or "").strip()
            if parent_sequence and location:
                try:
                    reproduced = extract_insdc_location(parent_sequence, location)
                except Exception as exc:
                    feature_errors = [f"legacy_feature_invalid_location:{exc}"]
                else:
                    if reproduced == sequence:
                        derived = dict(record)
                        derived["record_role"] = "whole_record"
                        derived["cds_features"] = [
                            {
                                "feature_id": f"{accession}:CDS:legacy",
                                "feature_type": "CDS",
                                "location": location,
                                "strand": legacy_derivation.get("strand"),
                                "codon_start": legacy_derivation.get("codon_start"),
                                "transl_table": legacy_derivation.get("transl_table"),
                                "gene": record.get("gene"),
                                "product": record.get("product"),
                                "protein_id": record.get("protein_id"),
                                "partial": bool(record.get("partial")),
                            }
                        ]
                        verified, errors = _annotated_cds_candidates(
                            derived,
                            accession=accession,
                            source_database=source_database,
                            parent_sequence=parent_sequence,
                        )
                        feature_errors = errors
                        if verified and verified[0].get("sequence") == sequence:
                            candidates.extend(verified)
                            continue
                    else:
                        feature_errors = ["legacy_feature_sequence_derivation_mismatch"]

        if has_dna:
            resolved_type = "whole_record_candidate"
            evidence_role = "whole_record"
        else:
            resolved_type = "nucleotide_metadata"
            evidence_role = "nucleotide_metadata"
        identity_warnings = list(record.get("identity_warnings") or [])
        if str(source_type).lower() in {"cds", "cds_candidate", "cds_feature"}:
            identity_warnings.append(
                "legacy_cds_candidate_missing_verifiable_feature_derivation"
            )
        identity_warnings.extend(feature_errors)
        candidates.append({
            "candidate_id": f"ncbi_nucleotide:{accession or 'unknown'}",
            "source_database": source_database,
            "source_accession": accession,
            "source_sequence_type": source_type,
            "record_role": record_role,
            "title_sequence_hint": record.get("title_sequence_hint"),
            "resolved_sequence_type": resolved_type,
            "title": record.get("title"),
            "organism": record.get("organism"),
            "sequence": sequence,
            "sequence_length": len(sequence) or record.get("sequence_length") or record.get("length") or 0,
            "evidence_role": evidence_role,
            "derivation": None,
            "identity_warnings": identity_warnings,
        })
    return candidates


def _from_ena_nucleotide(data: dict[str, Any]) -> list[dict[str, Any]]:
    # ENA records share search_ncbi_nucleotide's shape; reuse the parser and
    # relabel provenance so downstream shows the true source (EBI ENA, not NCBI).
    candidates = _from_ncbi_nucleotide(data)
    for c in candidates:
        acc = c.get("source_accession") or "unknown"
        feature_id = c.get("feature_id")
        c["candidate_id"] = (
            f"ena_nucleotide:{feature_id}"
            if feature_id
            else f"ena_nucleotide:{acc}"
        )
        c["source_database"] = "EBI ENA"
    return candidates


def _score_candidate(
    candidate: dict[str, Any],
    *,
    requested_target: str,
    requested_variant: str,
) -> int:
    score = 0
    try:
        provider_match_score = max(0, int(candidate.get("match_score") or 0))
    except (TypeError, ValueError):
        provider_match_score = 0
    # Preserve source-type precedence while allowing structured exact evidence
    # to outrank incidental substring hits from the same provider.
    score += min(provider_match_score, 400)
    if _provider_reports_exact_match(candidate):
        score += 100
    text = _candidate_text(candidate)
    terms = _target_terms(requested_target, requested_variant)
    if candidate.get("evidence_role") == "sequence_bearing":
        score += 120
    elif candidate.get("evidence_role") == "whole_record":
        score += 20
    elif candidate.get("resolved_sequence_type") == "derived_variant_protein":
        score += 90
    elif candidate.get("source_sequence_type") == "protein":
        score += 55
    elif candidate.get("evidence_role") == "gene_level_identity":
        score += 30

    for term in terms:
        if term and term in text:
            score += 35

    source_type = str(candidate.get("source_sequence_type") or "")
    if source_type in {"cds_candidate", "cds_feature"}:
        score += 30
    elif source_type == "nucleotide":
        score += 15

    length = int(candidate.get("sequence_length") or 0)
    if 150 <= length <= 5000:
        score += 10
    return score


def _candidate_sequence_sha256(candidate: dict[str, Any]) -> str:
    declared = str(candidate.get("sequence_sha256") or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", declared):
        return declared
    sequence = normalize_sequence(str(candidate.get("sequence") or ""))
    return _sha256(sequence) if sequence else ""


def _matching_protein_reference(
    selected: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, bool]:
    """Return an exact translation-equivalent protein reference, if present.

    The boolean reports whether relevant protein evidence existed at all, so a
    caller can record that it was intentionally not bound after a mismatch.
    """

    if selected.get("evidence_role") != "sequence_bearing":
        return None, False
    try:
        translated = _translate_complete_cds(
            str(selected.get("sequence") or ""),
            selected.get("transl_table"),
        )
    except ValueError:
        return None, False

    protein_candidates = [
        candidate
        for candidate in candidates
        if candidate.get("source_sequence_type") == "protein"
        and candidate.get("eligible")
        and normalize_sequence(str(candidate.get("sequence") or "")).rstrip("*")
    ]
    if not protein_candidates:
        return None, False
    matches = [
        candidate
        for candidate in protein_candidates
        if normalize_sequence(str(candidate.get("sequence") or "")).rstrip("*")
        == translated
    ]
    if not matches:
        return None, True
    return max(matches, key=lambda item: int(item.get("score") or 0)), True


def _accession_matches(candidate: dict[str, Any], value: str) -> bool:
    requested = str(value or "").strip().upper()
    observed = str(candidate.get("source_accession") or "").strip().upper()
    if not requested or not observed:
        return False
    observed_stable = observed.rsplit(".", 1)[0] if re.fullmatch(r".+\.\d+", observed) else observed
    return requested == observed or requested == observed_stable


def _candidate_id_equivalent(requested: Any, observed: Any) -> bool:
    """Compare provider candidate IDs across an accession-version upgrade.

    Older discovery artifacts may contain ``ena_nucleotide:M62653:CDS:1``
    because the UniProt cross-reference was unversioned, while a later direct
    ENA fetch emits ``ena_nucleotide:M62653.1:CDS:1``.  These identify the same
    provider, accession family, and CDS feature ordinal.  Treat them as
    equivalent only when the source prefix and feature suffix are identical;
    if both sides carry explicit versions they must match exactly.  The caller
    still requires a unique match, so two different versions remain an
    ambiguity rather than being silently selected.
    """

    requested_text = str(requested or "").strip()
    observed_text = str(observed or "").strip()
    if not requested_text or not observed_text:
        return False
    if requested_text == observed_text:
        return True

    requested_parts = requested_text.split(":")
    observed_parts = observed_text.split(":")
    if len(requested_parts) < 3 or len(observed_parts) < 3:
        return False
    if requested_parts[0].casefold() != observed_parts[0].casefold():
        return False
    if requested_parts[2:] != observed_parts[2:]:
        return False

    requested_accession = requested_parts[1].strip().upper()
    observed_accession = observed_parts[1].strip().upper()
    if not requested_accession or not observed_accession:
        return False
    requested_match = re.fullmatch(r"(?P<base>.+?)(?:\.(?P<version>\d+))?", requested_accession)
    observed_match = re.fullmatch(r"(?P<base>.+?)(?:\.(?P<version>\d+))?", observed_accession)
    if requested_match is None or observed_match is None:
        return False
    if requested_match.group("base") != observed_match.group("base"):
        return False
    requested_version = requested_match.group("version")
    observed_version = observed_match.group("version")
    return requested_version is None or observed_version is None


def _choose_candidate(
    candidates: list[dict[str, Any]],
    *,
    requested_target: str,
    requested_variant: str,
    selected_accession: str = "",
    selected_candidate_id: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """Choose only an exact selection or a sole eligible source object.

    Equal sequence bytes prove that candidates are sequence-equivalent; they do
    not authorize the resolver to choose accession/provenance for the user.
    Multiple eligible source records therefore remain an explicit selection
    boundary even when every record has the same normalized sequence hash.
    """

    sequence_candidates = [
        candidate for candidate in candidates if _candidate_sequence_sha256(candidate)
    ]
    if not sequence_candidates:
        return None, "no_sequence_bearing_candidate"

    if selected_candidate_id:
        matches = [
            candidate
            for candidate in sequence_candidates
            if _candidate_id_equivalent(
                selected_candidate_id, candidate.get("candidate_id")
            )
        ]
        if len(matches) == 1:
            return matches[0], "explicit_candidate_id"
        return None, "selected_candidate_id_not_unique"

    explicit_accession = str(selected_accession or "").strip()
    if explicit_accession:
        matches = [
            candidate
            for candidate in sequence_candidates
            if _accession_matches(candidate, explicit_accession)
        ]
        if len(matches) == 1:
            return matches[0], "explicit_accession"
        return None, "selected_accession_missing_or_ambiguous"

    # A user-supplied target/variant that is itself an accession is an exact
    # selection.  A normal biological name must never be treated as one merely
    # because it scores highest.
    for value in (requested_variant, requested_target):
        matches = [
            candidate
            for candidate in sequence_candidates
            if _accession_matches(candidate, value)
        ]
        if len(matches) == 1:
            return matches[0], "requested_exact_accession"

    if len(sequence_candidates) == 1:
        return sequence_candidates[0], "single_eligible_source"

    hashes = {_candidate_sequence_sha256(candidate) for candidate in sequence_candidates}
    if len(hashes) == 1:
        return None, "multiple_equivalent_sequence_sources"
    return None, "multiple_distinct_sequence_hashes"


def _protein_fallback_source_outcome(
    provider_statuses: list[dict[str, Any]],
) -> str:
    """Classify whether an explicit protein-to-DNA fallback may be offered."""

    nucleotide = [
        item
        for item in provider_statuses
        if item.get("provider") in {"NCBI Nucleotide", "EBI ENA"}
    ]
    if not nucleotide:
        return "nucleotide_search_not_run"
    if any(item.get("availability") != "available" for item in nucleotide):
        return "partial_evidence"
    if any(int(item.get("evidence_count") or 0) > 0 for item in nucleotide):
        return "nucleotide_candidates_unresolved"
    if any(
        item.get("status") not in {"success", "no_match"}
        or item.get("bridge_status") not in {None, "no_match"}
        for item in nucleotide
    ):
        return "partial_evidence"
    return "nucleotide_no_match_confirmed"


def resolve_multisource_identity(
    *,
    requested_target: str,
    requested_variant: str,
    gene_slug: str,
    uniprot_results: str = "",
    ncbi_gene_results: str = "",
    ncbi_nucleotide_results: str = "",
    ena_nucleotide_results: str | list[str] = "",
    ena_metadata_results: str = "",
    input_inventory: str = "",
    expected_input_inventory_sha256: str = "",
    output_fasta: str = "",
    output_identity: str,
    output_candidates: str,
    output_review_payload: str,
    resolution_mode: str = _RESOLUTION_MODE_LEGACY,
    selected_accession: str = "",
    selected_candidate_id: str = "",
) -> dict[str, Any]:
    resolution_mode = str(resolution_mode or "").strip()
    if resolution_mode not in _RESOLUTION_MODES:
        raise ValueError("unsupported_resolution_mode")
    if resolution_mode == _RESOLUTION_MODE_DISCOVERY and (
        selected_accession or selected_candidate_id
    ):
        raise ValueError("discovery_mode_forbids_selected_identity_fields")
    if resolution_mode == _RESOLUTION_MODE_SELECTED_IDENTITY and not (
        selected_accession and selected_candidate_id
    ):
        raise ValueError(
            "selected_identity_mode_requires_accession_and_candidate_id"
        )

    variant = requested_variant or requested_target
    if not output_fasta:
        identity_dir = os.path.dirname(os.path.abspath(output_identity))
        output_fasta = os.path.join(
            identity_dir,
            f"{gene_slug or 'gene'}_reference.fasta",
        )
    candidates: list[dict[str, Any]] = []
    provider_statuses: list[dict[str, Any]] = []
    input_inventory_binding: dict[str, Any] | None = None
    ena_result_paths = _result_paths(ena_nucleotide_results)
    if expected_input_inventory_sha256 and not input_inventory:
        raise ValueError(
            "expected_input_inventory_sha256_requires_input_inventory"
        )

    protected_paths = {
        Path(value).resolve(strict=False)
        for value in (
            uniprot_results,
            ncbi_gene_results,
            ncbi_nucleotide_results,
            *ena_result_paths,
            ena_metadata_results,
            input_inventory,
            output_candidates,
            output_review_payload,
        )
        if value
    }

    def clear_unresolved_outputs() -> None:
        """Remove stale success artifacts before returning a review boundary."""

        for value in (output_identity, output_fasta):
            if not value:
                continue
            path = Path(value)
            if path.resolve(strict=False) in protected_paths:
                continue
            try:
                path.unlink()
            except (FileNotFoundError, IsADirectoryError):
                pass

    if input_inventory:
        uploaded_candidates, input_inventory_binding = _from_input_inventory(
            input_inventory,
            expected_sha256=expected_input_inventory_sha256,
        )
        candidates.extend(uploaded_candidates)
        uploaded_observation = _provider_observation(
            "User Upload",
            {"status": "success", "records": uploaded_candidates},
            collection_key="records",
        )
        uploaded_observation["artifact"] = input_inventory_binding["path"]
        uploaded_observation["artifact_sha256"] = input_inventory_binding[
            "sha256"
        ]
        provider_statuses.append(uploaded_observation)

    if uniprot_results:
        uniprot_payload = _load_json(uniprot_results)
        provider_statuses.append(
            _provider_observation(
                "UniProt",
                uniprot_payload,
                collection_key="results",
            )
        )
        if isinstance(uniprot_payload.get("results"), list):
            candidates.extend(_from_uniprot(
                uniprot_payload,
                requested_target=requested_target,
                requested_variant=variant,
            ))
    if ncbi_gene_results:
        ncbi_gene_payload = _load_json(ncbi_gene_results)
        provider_statuses.append(
            _provider_observation(
                "NCBI Gene",
                ncbi_gene_payload,
                collection_key="records",
            )
        )
        if isinstance(ncbi_gene_payload.get("records"), list):
            candidates.extend(_from_ncbi_gene(ncbi_gene_payload))
    if ncbi_nucleotide_results:
        ncbi_nucleotide_payload = _load_json(ncbi_nucleotide_results)
        provider_statuses.append(
            _provider_observation(
                "NCBI Nucleotide",
                ncbi_nucleotide_payload,
                collection_key="records",
            )
        )
        if isinstance(ncbi_nucleotide_payload.get("records"), list):
            candidates.extend(_from_ncbi_nucleotide(ncbi_nucleotide_payload))
    ena_payload: dict[str, Any] = {}
    ena_metadata_payload: dict[str, Any] = {}
    ena_candidates: list[dict[str, Any]] = []
    explicit_requested_accessions: list[str] = []
    if ena_result_paths:
        ena_payload = {"records": [], "requested_accessions": []}
        merged_requested_accessions: list[str] = []
        merged_accession_keys: set[str] = set()
        record_hashes_by_accession: dict[str, set[str]] = {}
        for ena_result_path in ena_result_paths:
            payload = _load_json(ena_result_path)
            target_error = _ena_target_provenance_error(
                payload,
                requested_target=requested_target,
                requested_variant=variant,
            )
            if target_error:
                invalid_payload = {
                    "status": "invalid_input",
                    "bridge_status": "invalid_input",
                    "records": [],
                    "error_type": "requested_target_mismatch",
                }
                observation = _provider_observation(
                    "EBI ENA",
                    invalid_payload,
                    collection_key="records",
                )
                observation["artifact"] = _review_artifact_path(ena_result_path)
                observation["error"] = target_error
                provider_statuses.append(observation)
                continue

            explicit_requested_accessions.extend(
                _payload_explicit_requested_accessions(payload)
            )

            observation = _provider_observation(
                "EBI ENA",
                payload,
                collection_key="records",
            )
            observation["artifact"] = _review_artifact_path(ena_result_path)
            provider_statuses.append(observation)
            records = payload.get("records")
            if isinstance(records, list):
                ena_payload["records"].extend(records)
                ena_candidates.extend(_from_ena_nucleotide(payload))
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    stable, versioned = _accession_parts(record.get("accession"))
                    accession_key = str(versioned or stable or "").upper()
                    sequence = normalize_sequence(str(record.get("sequence") or ""))
                    if accession_key and sequence:
                        record_hashes_by_accession.setdefault(
                            accession_key,
                            set(),
                        ).add(_sha256(sequence))
            for raw_accession in payload.get("requested_accessions") or []:
                accession = str(raw_accession or "").strip()
                stable, _versioned = _accession_parts(accession)
                key = str(stable or "").upper()
                if accession and key and key not in merged_accession_keys:
                    merged_accession_keys.add(key)
                    merged_requested_accessions.append(accession)
        ena_payload["requested_accessions"] = merged_requested_accessions
        conflicting_accessions = {
            accession
            for accession, hashes in record_hashes_by_accession.items()
            if len(hashes) > 1
        }
        for candidate in ena_candidates:
            stable, versioned = _accession_parts(candidate.get("source_accession"))
            accession_key = str(versioned or stable or "").upper()
            if accession_key in conflicting_accessions:
                candidate["source_artifact_conflict"] = True
                candidate["source_artifact_conflict_hashes"] = sorted(
                    record_hashes_by_accession[accession_key]
                )
        candidates.extend(_dedupe_source_candidates(ena_candidates))
    if ena_metadata_results:
        ena_metadata_payload = _load_json(ena_metadata_results)
        target_error = _ena_target_provenance_error(
            ena_metadata_payload,
            requested_target=requested_target,
            requested_variant=variant,
        )
        if target_error:
            invalid_payload = {
                "status": "invalid_input",
                "records": [],
                "error_type": "requested_target_mismatch",
            }
            observation = _provider_observation(
                "EBI ENA",
                invalid_payload,
                collection_key="records",
            )
            observation["artifact"] = _review_artifact_path(ena_metadata_results)
            observation["error"] = target_error
            provider_statuses.append(observation)
            ena_metadata_payload = {}
        else:
            explicit_requested_accessions.extend(
                _payload_explicit_requested_accessions(ena_metadata_payload)
            )
            # A query-only ENA invocation can still become an exact accession
            # fetch when target_intent.v1 contains one explicitly labelled
            # accession. Preserve the artifact as metadata for ranked recovery,
            # but also consume any actual sequence/CDS evidence it contains.
            metadata_records = ena_metadata_payload.get("records")
            if isinstance(metadata_records, list) and any(
                isinstance(record, dict)
                and bool(normalize_sequence(str(record.get("sequence") or "")))
                for record in metadata_records
            ):
                observation = _provider_observation(
                    "EBI ENA",
                    ena_metadata_payload,
                    collection_key="records",
                )
                observation["artifact"] = _review_artifact_path(
                    ena_metadata_results
                )
                provider_statuses.append(observation)
                promoted = _from_ena_nucleotide(ena_metadata_payload)
                candidates.extend(_dedupe_source_candidates(promoted))
                ena_payload = {
                    "records": list(metadata_records),
                    "requested_accessions": list(
                        ena_metadata_payload.get("requested_accessions") or []
                    ),
                }

    for candidate in candidates:
        candidate["score"] = _score_candidate(
            candidate,
            requested_target=requested_target,
            requested_variant=variant,
        )

    # Enforce the deterministic relevance filter: drop "-like" look-alikes,
    # Fragment/partial records, and truncated entries. Disqualified candidates
    # stay in the report (flagged) but are never selected.
    _apply_relevance_filter(
        candidates,
        requested_target=requested_target,
        requested_variant=variant,
        selected_accession=selected_accession,
        selected_candidate_id=selected_candidate_id,
        requested_accessions=explicit_requested_accessions,
    )
    if resolution_mode == _RESOLUTION_MODE_DISCOVERY:
        for candidate in candidates:
            if (
                candidate.get("eligible") is True
                and candidate.get("evidence_role") != "sequence_bearing"
            ):
                candidate["eligible"] = False
                candidate["disqualification_reason"] = (
                    "public_candidate_not_sequence_bearing_dna_or_cds"
                )

    eligible = [c for c in candidates if c.get("eligible")]
    eligible_dna = [
        candidate
        for candidate in eligible
        if candidate.get("evidence_role") == "sequence_bearing"
    ]
    eligible_proteins = [
        candidate
        for candidate in eligible
        if candidate.get("source_sequence_type") == "protein"
    ]

    # The audit artifact shows every candidate, eligible first, then by score;
    # disqualified rows keep their reason.  The user-facing review omits pure
    # name-mismatch noise while retaining biologically relevant exclusions
    # (variant derivation, fusion/extension, partial/vector records, and so on).
    ranked_display = sorted(
        candidates,
        key=lambda item: (1 if item.get("eligible") else 0, int(item.get("score") or 0)),
        reverse=True,
    )
    # Protein evidence is provenance for a DNA/CDS candidate and must not create
    # a false multi-hash selection collision. It enters the selection pool only
    # as an explicit back-translation fallback after nucleotide sources report
    # a valid no-match.
    selection_pool = eligible_dna if eligible_dna else eligible_proteins
    ranked = sorted(
        selection_pool,
        key=lambda item: int(item.get("score") or 0),
        reverse=True,
    )
    filtered_out = [_brief(c) for c in candidates if not c.get("eligible")]
    candidates_payload = {
        "schema_version": "sequence_candidates.v1",
        "requested_target": requested_target,
        "requested_variant": variant,
        "provider_statuses": provider_statuses,
        "candidates": [_brief(candidate) for candidate in ranked_display],
    }
    if input_inventory_binding is not None:
        candidates_payload["input_inventory"] = input_inventory_binding
    _write_json(output_candidates, candidates_payload)
    review_candidates = []
    for candidate in ranked_display:
        if candidate.get("disqualification_reason") == (
            "requested_target_not_supported_by_candidate_names"
        ):
            continue
        row = {**_brief(candidate), "requested_target": requested_target}
        row_id = _candidate_row_id(row)
        if row_id:
            row["candidate_row_id"] = row_id
        review_candidates.append(row)

    def candidate_set_review_result(*, reason: str) -> dict[str, Any]:
        """Return the initial discovery set without materializing identity V3."""

        eligible_count = sum(
            1
            for candidate in review_candidates
            if candidate.get("eligible") is True
            and not candidate.get("disqualification_reason")
            and _candidate_sequence_sha256(candidate)
        )
        if eligible_count < 1:
            raise ValueError("candidate_set_requires_eligible_sequence")
        unique_sequence_count = len(
            {
                sequence_hash
                for candidate in ranked
                if (sequence_hash := _candidate_sequence_sha256(candidate))
            }
        )
        review_payload = {
            "decision": "requires_review",
            "review_type": "sequence_selection",
            "requested_target": requested_target,
            "requested_variant": variant,
            "resolution_mode": _RESOLUTION_MODE_DISCOVERY,
            "selection_mode": "multiple",
            "selection_subject": "source_record",
            "eligible_count": eligible_count,
            "unique_sequence_count": unique_sequence_count,
            "selection_gate": {
                "status": "requires_review",
                "reason": reason,
                "invariant": (
                    "discovery mode always returns a user-selected candidate set; "
                    "it never materializes sequence_identity.v3, including when "
                    "only one eligible source or one exact accession is present"
                ),
            },
            "candidates": review_candidates,
            "filtered_out": filtered_out,
            "provider_statuses": provider_statuses,
            "artifacts": {"candidates": output_candidates},
        }
        clear_unresolved_outputs()
        _write_json(
            output_review_payload,
            _bind_candidate_selection_interaction(review_payload),
        )
        output_artifacts = [
            {
                "role": "sequence_candidates",
                "path": str(Path(output_candidates).expanduser().resolve()),
                "sha256": f"sha256:{_file_sha256(output_candidates)}",
            },
            {
                "role": "sequence_candidate_review_payload",
                "path": str(Path(output_review_payload).expanduser().resolve()),
                "sha256": f"sha256:{_file_sha256(output_review_payload)}",
            },
        ]
        return {
            **_review_interaction_result_fields(review_payload),
            "status": "requires_review",
            "review_type": "sequence_selection",
            "summary": "Sequence discovery candidates are ready for selection",
            "output_files": {
                "candidates": output_candidates,
                "review_payload": output_review_payload,
            },
            "output_artifacts": output_artifacts,
            "candidates": review_candidates,
            "resolution_mode": _RESOLUTION_MODE_DISCOVERY,
            "selection_mode": "multiple",
            "selection_subject": "source_record",
            "eligible_count": eligible_count,
            "unique_sequence_count": unique_sequence_count,
            "reason": reason,
            "error": None,
        }

    if resolution_mode == _RESOLUTION_MODE_DISCOVERY and ranked:
        return candidate_set_review_result(reason="discovery_candidates_ready")

    if not eligible_dna and eligible_proteins:
        protein_source_outcome = _protein_fallback_source_outcome(provider_statuses)
        selected_protein, protein_selection_reason = _choose_candidate(
            sorted(
                eligible_proteins,
                key=lambda item: int(item.get("score") or 0),
                reverse=True,
            ),
            requested_target=requested_target,
            requested_variant=variant,
            selected_accession=selected_accession,
            selected_candidate_id=selected_candidate_id,
        )
        explicitly_selected_protein = (
            selected_protein is not None
            and protein_selection_reason
            in {
                "explicit_accession",
                "explicit_candidate_id",
                "requested_exact_accession",
            }
        )
        selected_verified_upload = bool(
            selected_protein is not None
            and selected_protein.get("verified_uploaded_input") is True
        )
        uploaded_protein_selection_pending = bool(
            selected_protein is None
            and any(
                candidate.get("verified_uploaded_input") is True
                for candidate in eligible_proteins
            )
        )
        if selected_verified_upload:
            ranked = [selected_protein]
        elif uploaded_protein_selection_pending:
            # Let the normal source-record card collect one exact uploaded
            # candidate. A later explicit selection of a public protein still
            # re-enters the nucleotide-fallback gate below.
            pass
        elif not (
            protein_source_outcome == "nucleotide_no_match_confirmed"
            and explicitly_selected_protein
        ):
            fallback_available = (
                protein_source_outcome == "nucleotide_no_match_confirmed"
            )
            if fallback_available:
                status = "requires_review"
                summary = "Protein reference requires explicit fallback selection"
                error = (
                    "Nucleotide sources completed with no sequence-bearing match. "
                    "A protein reference may be selected explicitly for a separately "
                    "reviewed back-translation path; it is not an assembly-ready CDS."
                )
                decision_owner = "user"
                missing_fields: list[str] = []
                recommended_action = (
                    "Select exactly one protein accession only if protein-to-DNA "
                    "back-translation is intended."
                )
                selection_subject = "source_record"
            else:
                status = "requires_input"
                summary = "Nucleotide sequence discovery is incomplete"
                error = (
                    "Protein-only evidence cannot resolve an assembly sequence while "
                    "nucleotide discovery is incomplete, unavailable, invalid, or has "
                    "unresolved nucleotide candidates. Continue agent-owned nucleotide "
                    "recovery before asking the user to choose a protein fallback."
                )
                decision_owner = "agent"
                missing_fields = ["available_sequence_source"]
                recommended_action = (
                    "Run or recover an assigned nucleotide source and rerun the resolver; "
                    "do not emit a sequence identity or FASTA from protein-only evidence."
                )
                selection_subject = None
            review_payload = {
                "decision": status,
                "requested_target": requested_target,
                "requested_variant": variant,
                "error": error,
                "candidates": review_candidates,
                "filtered_out": filtered_out,
                "provider_statuses": provider_statuses,
                "source_outcome": (
                    "protein_fallback_available"
                    if fallback_available
                    else protein_source_outcome
                ),
                "decision_owner": decision_owner,
                "missing_fields": missing_fields,
                "recommended_action": recommended_action,
                "artifacts": {"candidates": output_candidates},
                "identity_warnings": [
                    "protein_only_evidence_is_not_an_assembly_ready_cds"
                ],
            }
            if selection_subject:
                review_payload.update(
                    {
                        "selection_mode": "single",
                        "selection_subject": selection_subject,
                    }
                )
            clear_unresolved_outputs()
            _write_json(
                output_review_payload,
                _bind_candidate_selection_interaction(review_payload),
            )
            return {
                **_review_interaction_result_fields(review_payload),
                "status": status,
                "summary": summary,
                "output_files": {
                    "candidates": output_candidates,
                    "review_payload": output_review_payload,
                },
                "candidates": review_candidates,
                "decision_owner": decision_owner,
                "missing_fields": missing_fields,
                "recommended_action": recommended_action,
                "provider_statuses": provider_statuses,
                "source_outcome": review_payload["source_outcome"],
                "reason": error,
                "error": None,
            }
        else:
            ranked = [selected_protein]

    if not ranked:
        ambiguous_with_eligible_sources = False
        all_filtered = bool(candidates) and not eligible
        # When the eligible pool is empty ONLY because every remaining candidate
        # was a vector/plasmid backbone (not an insert-only CDS), surface the
        # precise-CDS message — the caller must supply/select an insert accession.
        only_vectors_left = all_filtered and all(
            c.get("disqualification_reason") == "vector_or_plasmid_record"
            for c in candidates
            if not c.get("eligible")
        )
        only_unextracted_whole_records = all_filtered and all(
            c.get("disqualification_reason")
            == "whole_record_requires_cds_extraction"
            for c in candidates
            if not c.get("eligible")
        )
        only_sequence_missing = all_filtered and all(
            c.get("disqualification_reason") == "candidate_sequence_missing"
            for c in candidates
            if not c.get("eligible")
        )
        unavailable_providers = [
            item
            for item in provider_statuses
            if item.get("availability") == "unavailable"
        ]
        available_providers = [
            item
            for item in provider_statuses
            if item.get("availability") == "available"
        ]
        invalid_providers = [
            item
            for item in provider_statuses
            if item.get("availability") == "invalid_artifact"
        ]
        source_outcome = (
            "sources_unavailable"
            if provider_statuses and len(unavailable_providers) == len(provider_statuses)
            else "invalid_artifacts"
            if provider_statuses and len(invalid_providers) == len(provider_statuses)
            else "partial_evidence"
            if (
                (unavailable_providers or invalid_providers)
                and (
                    not candidates
                    or all(
                        candidate.get("disqualification_reason")
                        == "candidate_sequence_missing"
                        for candidate in candidates
                    )
                )
            )
            else "no_match"
            if not candidates and available_providers
            else "no_eligible_match"
            if all_filtered
            else "candidate_selection_required"
        )
        infrastructure_recovery = source_outcome in {
            "sources_unavailable",
            "invalid_artifacts",
            "partial_evidence",
        }
        metadata_records = ena_metadata_payload.get("records")
        ranked_recovery = (
            _ranked_ena_recovery(
                ena_metadata_payload,
                (
                    ena_payload
                    if ena_result_paths
                    else {"records": [], "requested_accessions": []}
                ),
                requested_target=requested_target,
                requested_variant=variant,
            )
            if isinstance(metadata_records, list)
            and bool(metadata_records)
            and not selected_accession
            and not selected_candidate_id
            and not infrastructure_recovery
            else None
        )
        ranked_candidate_recovery = bool(
            ranked_recovery and not ranked_recovery.get("exhausted")
        )
        ranked_recovery_exhausted = bool(
            ranked_recovery and ranked_recovery.get("exhausted")
        )
        agent_recovery = bool(
            infrastructure_recovery
            or (
                (
                    ranked_candidate_recovery
                    or only_unextracted_whole_records
                    or only_sequence_missing
                )
                and not ranked_recovery_exhausted
                and not selected_accession
                and not selected_candidate_id
            )
        )
        if infrastructure_recovery:
            summary = (
                "Sequence sources are unavailable"
                if source_outcome == "sources_unavailable"
                else "Sequence source artifacts are invalid"
                if source_outcome == "invalid_artifacts"
                else "Sequence discovery is incomplete because a source is unavailable"
            )
            error = (
                "Assigned sequence evidence is unavailable or contract-invalid, so "
                "this run cannot distinguish a true no-match from an execution or "
                "provider failure. Repair or rerun the assigned source; do not ask "
                "the user for FASTA as though the databases returned a valid empty result."
            )
        elif ranked_candidate_recovery:
            source_outcome = "ranked_candidates_remaining"
            next_candidate = ranked_recovery.get("next_candidate") or {}
            summary = "Ranked sequence candidate requires automatic recovery"
            error = (
                "The fetched accession did not pass deterministic target-identity "
                "validation. Fetch the next unused accession from the target-bound "
                "metadata ranking and rerun the resolver; do not ask the user for "
                "FASTA while this bounded recovery remains. Next accession: "
                f"{next_candidate.get('accession') or 'unresolved'}."
            )
        elif ranked_recovery_exhausted:
            source_outcome = "ranked_recovery_exhausted"
            summary = "Ranked sequence recovery is exhausted"
            error = (
                "The bounded target-bound accession recovery has been exhausted "
                "without a verifiable full-length sequence. Request an exact CDS "
                "or nucleotide accession, or a verified FASTA sequence, from the "
                "user before downstream design."
            )
        elif only_vectors_left:
            summary = "Sequence identity requires precise CDS selection"
            error = (
                "Every candidate is a vector/plasmid backbone rather than an "
                "insert-only CDS. User/expert must provide or select a precise "
                "CDS/accession before downstream design."
            )
        elif only_unextracted_whole_records:
            summary = "Sequence identity requires CDS feature extraction"
            error = (
                "Every nucleotide candidate is a whole accession record without "
                "a verifiable CDS feature. Fetch the next ranked annotated record "
                "or provide an exact CDS accession/FASTA before downstream design."
            )
        elif only_sequence_missing:
            summary = "Sequence identity has no sequence-bearing evidence"
            error = (
                "Every candidate contains identity metadata but no actual sequence. "
                "Recover a versioned nucleotide/CDS accession from the assigned "
                "search providers, or request an exact CDS accession/FASTA if no "
                "sequence-bearing source is available."
            )
        elif all_filtered:
            summary = "No eligible sequence matched the requested target"
            error = (
                "All candidates were excluded by the relevance filter "
                "(target-name mismatch / -like / fragment / partial / too short / "
                "vector-or-plasmid); "
                "no full-length target remains. Provide an exact accession or "
                "a verified FASTA sequence before downstream design."
            )
        elif ambiguous_with_eligible_sources:
            summary = "Sequence identity requires user/expert selection"
            error = "The requested target is ambiguous; select exactly one source record."
        else:
            summary = "Sequence identity requires exact sequence input"
            error = (
                "No sequence candidate was found. Provide an exact CDS accession or "
                "upload/paste a verified FASTA sequence before downstream design."
            )
        unresolved_status = (
            "requires_review" if ambiguous_with_eligible_sources else "requires_input"
        )
        review_payload = {
            "decision": unresolved_status,
            "requested_target": requested_target,
            "requested_variant": variant,
            "error": error,
            "candidates": review_candidates,
            "filtered_out": filtered_out,
            "provider_statuses": provider_statuses,
            "source_outcome": source_outcome,
            "artifacts": {"candidates": output_candidates},
        }
        if ambiguous_with_eligible_sources:
            review_payload.update(
                {
                    "selection_mode": "single",
                    "selection_subject": "source_record",
                }
            )
        else:
            review_payload.update(
                {
                    "review_type": "input_required",
                    "decision_owner": "agent" if agent_recovery else "user",
                    "missing_fields": (
                        ["available_sequence_source"]
                        if infrastructure_recovery
                        else ["accession"]
                        if agent_recovery
                        else ["exact_cds_sequence_or_fasta"]
                    ),
                    "recommended_action": (
                        "Use an assigned alternate provider or retry after the unavailable "
                        "provider recovers. Preserve the requested target and do not "
                        "convert this outage into a user sequence-upload request."
                        if infrastructure_recovery
                        else (
                            "Fetch the next unused ENA accession listed in recovery."
                            "next_fetch_accessions, preserve the metadata artifact, "
                            "and rerun the resolver without --selected-accession."
                        )
                        if ranked_candidate_recovery
                        else
                        "Fetch the next accession in the original metadata_rank "
                        "order and rerun the resolver. After three ranked records "
                        "lack a verifiable CDS feature, request an exact CDS "
                        "accession or FASTA from the user."
                        if agent_recovery
                        else "Request an exact CDS accession or FASTA from the user."
                    ),
                }
            )
            if agent_recovery and not infrastructure_recovery:
                review_payload.update(
                    {
                        "recovery_scope": "next_ranked_metadata_accession",
                        "same_accession_retry_allowed": False,
                    }
                )
            if ranked_candidate_recovery and ranked_recovery is not None:
                ranked_recovery["metadata_artifact"] = _review_artifact_path(
                    ena_metadata_results
                )
                review_payload["recovery"] = ranked_recovery
            if not agent_recovery:
                input_contract = _input_contract_binding(
                    "exact_sequence_source"
                )
                review_payload.update(
                    {
                        "input_contract_required": True,
                        "input_contract_id": input_contract["contract_id"],
                        "input_contract": input_contract,
                    }
                )
        if only_vectors_left:
            review_payload["identity_warnings"] = [
                "sequence_bearing_candidate_is_vector_record"
            ]
        elif only_unextracted_whole_records:
            review_payload["identity_warnings"] = list(
                dict.fromkeys(
                    [
                        "whole_record_requires_cds_extraction",
                        *(
                            warning
                            for candidate in candidates
                            for warning in (candidate.get("identity_warnings") or [])
                        ),
                    ]
                )
            )
        elif only_sequence_missing:
            review_payload["identity_warnings"] = list(
                dict.fromkeys(
                    [
                        "selected_candidate_has_no_actual_sequence",
                        *(
                            warning
                            for candidate in candidates
                            for warning in (candidate.get("identity_warnings") or [])
                        ),
                    ]
                )
            )
        clear_unresolved_outputs()
        _write_json(
            output_review_payload,
            _bind_candidate_selection_interaction(review_payload),
        )
        result = {
            **_review_interaction_result_fields(review_payload),
            "status": unresolved_status,
            "review_type": (
                "sequence_selection"
                if ambiguous_with_eligible_sources
                else "input_required"
            ),
            "summary": summary,
            "reasoning": (
                "Select exactly one eligible full-length sequence-bearing "
                "source record. Excluded evidence remains visible but cannot "
                "enter the downstream identity artifact."
                if ambiguous_with_eligible_sources
                else (
                    "Continue the bounded target-bound provider recovery before "
                    "requesting a sequence source from the user."
                    if agent_recovery
                    else "Use the declared typed input interaction to supply the exact missing sequence source."
                )
            ),
            "output_files": {
                "candidates": output_candidates,
                "review_payload": output_review_payload,
            },
            "candidates": review_candidates,
            "decision_owner": review_payload.get("decision_owner"),
            "missing_fields": review_payload.get("missing_fields") or [],
            "recommended_action": review_payload.get("recommended_action"),
            "provider_statuses": provider_statuses,
            "source_outcome": source_outcome,
            "reason": error,
            "error": None,
        }
        if not ambiguous_with_eligible_sources and not agent_recovery:
            result.update(
                {
                    "input_contract_required": True,
                    "input_contract_id": review_payload["input_contract_id"],
                    "input_contract": review_payload["input_contract"],
                }
            )
        for key in (
            "recovery_scope",
            "same_accession_retry_allowed",
            "recovery",
        ):
            if key in review_payload:
                result[key] = review_payload[key]
        return result
    selected, selection_reason = _choose_candidate(
        ranked,
        requested_target=requested_target,
        requested_variant=variant,
        selected_accession=selected_accession,
        selected_candidate_id=selected_candidate_id,
    )
    if resolution_mode == _RESOLUTION_MODE_SELECTED_IDENTITY:
        if selected is None:
            raise ValueError("selected_identity_candidate_not_found")
        if (
            not _candidate_id_equivalent(
                selected_candidate_id, selected.get("candidate_id")
            )
            or not _accession_matches(selected, selected_accession)
        ):
            raise ValueError("selected_identity_binding_mismatch")
    if selected is None:
        no_sequence = selection_reason == "no_sequence_bearing_candidate"
        unique_sequence_count = len(
            {
                sequence_hash
                for candidate in ranked
                if (sequence_hash := _candidate_sequence_sha256(candidate))
            }
        )
        review_payload = {
            "decision": "requires_review",
            "review_type": "sequence_selection",
            "requested_target": requested_target,
            "requested_variant": variant,
            "selection_mode": "multiple",
            "selection_subject": "source_record",
            "unique_sequence_count": unique_sequence_count,
            "selection_gate": {
                "status": "requires_review",
                "reason": selection_reason,
                "invariant": (
                    "automatic selection requires an exact accession/candidate id "
                    "or exactly one eligible sequence-bearing source record; an "
                    "initial ambiguous set requires an explicit one-or-more row choice"
                ),
            },
            "candidates": review_candidates,
            "filtered_out": filtered_out,
            "artifacts": {"candidates": output_candidates},
        }
        if no_sequence:
            review_payload["identity_warnings"] = [
                "selected_candidate_has_no_actual_sequence"
            ]
        clear_unresolved_outputs()
        _write_json(
            output_review_payload,
            _bind_candidate_selection_interaction(review_payload),
        )
        output_artifacts = [
            {
                "role": "sequence_candidates",
                "path": str(Path(output_candidates).expanduser().resolve()),
                "sha256": f"sha256:{_file_sha256(output_candidates)}",
            },
            {
                "role": "sequence_candidate_review_payload",
                "path": str(Path(output_review_payload).expanduser().resolve()),
                "sha256": f"sha256:{_file_sha256(output_review_payload)}",
            },
        ]
        return {
            **_review_interaction_result_fields(review_payload),
            "status": "requires_review",
            "review_type": "sequence_selection",
            "summary": (
                "Sequence identity has no sequence-bearing evidence"
                if no_sequence
                else "Sequence identity requires explicit candidate selection"
            ),
            "output_files": {
                "candidates": output_candidates,
                "review_payload": output_review_payload,
            },
            "output_artifacts": output_artifacts,
            "candidates": review_candidates,
            "selection_mode": "multiple",
            "selection_subject": "source_record",
            "unique_sequence_count": unique_sequence_count,
            "reason": str(review_payload["selection_gate"]["reason"]),
            "error": None,
        }

    sequence = str(selected.get("sequence") or "")
    has_sequence = bool(sequence)
    source_type = str(selected.get("source_sequence_type") or "unknown")
    source_database = str(selected.get("source_database") or "unknown")
    is_sequence_bearing = selected.get("evidence_role") == "sequence_bearing"
    vector_like = _is_vector_like(selected)
    if is_sequence_bearing and vector_like:
        review_payload = {
            "decision": "requires_review",
            "review_type": "sequence_selection",
            "requested_target": requested_target,
            "requested_variant": variant,
            "selection_mode": "single",
            "selection_subject": "source_record",
            "error": (
                "Best sequence-bearing candidate appears to be a vector/plasmid "
                "record rather than an insert-only CDS. User/expert must provide "
                "or select a precise CDS/accession before downstream design."
            ),
            "recommended_candidate": _brief(selected),
            "candidates": review_candidates,
            "artifacts": {"candidates": output_candidates},
            "identity_warnings": ["sequence_bearing_candidate_is_vector_record"],
        }
        clear_unresolved_outputs()
        _write_json(
            output_review_payload,
            _bind_candidate_selection_interaction(review_payload),
        )
        return {
            **_review_interaction_result_fields(review_payload),
            "status": "requires_review",
            "review_type": "sequence_selection",
            "summary": "Sequence identity requires precise CDS selection",
            "output_files": {
                "candidates": output_candidates,
                "review_payload": output_review_payload,
            },
            "selected_candidate": _brief(selected),
            "candidates": review_candidates,
            "reason": str(review_payload["error"]),
            "error": None,
        }

    if selected.get("evidence_role") == "whole_record":
        review_payload = {
            "decision": "requires_review",
            "review_type": "sequence_selection",
            "requested_target": requested_target,
            "requested_variant": variant,
            "selection_mode": "single",
            "selection_subject": "source_record",
            "error": (
                "The best nucleotide hit is a complete accession record, not an "
                "extracted CDS feature. Extract/confirm the CDS coordinates and "
                "record a derivation before downstream sequence design."
            ),
            "recommended_candidate": _brief(selected),
            "candidates": review_candidates,
            "artifacts": {"candidates": output_candidates},
            "identity_warnings": list(dict.fromkeys([
                "whole_record_requires_cds_extraction",
                *(selected.get("identity_warnings") or []),
            ])),
        }
        clear_unresolved_outputs()
        _write_json(
            output_review_payload,
            _bind_candidate_selection_interaction(review_payload),
        )
        return {
            **_review_interaction_result_fields(review_payload),
            "status": "requires_review",
            "review_type": "sequence_selection",
            "summary": "Sequence identity requires CDS feature extraction",
            "output_files": {
                "candidates": output_candidates,
                "review_payload": output_review_payload,
            },
            "selected_candidate": _brief(selected),
            "candidates": review_candidates,
            "reason": str(review_payload["error"]),
            "error": None,
        }

    if not has_sequence:
        review_payload = {
            "decision": "requires_review",
            "review_type": "sequence_selection",
            "requested_target": requested_target,
            "requested_variant": variant,
            "selection_mode": "single",
            "selection_subject": "source_record",
            "error": (
                "The best candidate contains identity metadata but no actual "
                "sequence. Select or fetch a versioned sequence record before "
                "downstream design."
            ),
            "recommended_candidate": _brief(selected),
            "candidates": review_candidates,
            "artifacts": {"candidates": output_candidates},
            "identity_warnings": ["selected_candidate_has_no_actual_sequence"],
        }
        clear_unresolved_outputs()
        _write_json(
            output_review_payload,
            _bind_candidate_selection_interaction(review_payload),
        )
        return {
            **_review_interaction_result_fields(review_payload),
            "status": "requires_review",
            "review_type": "sequence_selection",
            "summary": "Sequence identity has no sequence-bearing evidence",
            "output_files": {
                "candidates": output_candidates,
                "review_payload": output_review_payload,
            },
            "selected_candidate": _brief(selected),
            "candidates": review_candidates,
            "reason": str(review_payload["error"]),
            "error": None,
        }

    # Every resolver artifact is pending until trusted worker code materializes
    # an approved sibling after an explicit sequence-selection response.  The
    # confirmation bit describes review state, not whether bytes were fetched.
    requires_sequence_confirmation = True
    requires_user_confirmation = True

    identity_warnings = list(selected.get("identity_warnings") or [])
    if source_database == "UniProt":
        identity_warnings.append(
            "protein_only_evidence_requires_confirmation_before_nucleotide_design"
        )
    if is_sequence_bearing and source_type not in {
        "cds_candidate",
        "cds_feature",
        "nucleotide",
        "user_provided",
    }:
        identity_warnings.append(f"uncertain_nucleotide_source_type:{source_type}")

    protein_match, had_protein_evidence = _matching_protein_reference(
        selected, candidates
    )
    protein_reference: dict[str, Any] | None = None
    if protein_match is not None:
        protein_sequence = normalize_sequence(
            str(protein_match.get("sequence") or "")
        ).rstrip("*")
        protein_accession, protein_accession_version = _accession_parts(
            protein_match.get("source_accession")
        )
        if protein_accession:
            protein_reference = {
                "database": str(protein_match.get("source_database") or "UniProt"),
                "accession": protein_accession,
                "accession_version": protein_accession_version,
                "length": len(protein_sequence),
                "sha256": _sha256(protein_sequence),
            }
    elif had_protein_evidence:
        identity_warnings.append(
            "available_protein_evidence_not_translation_equivalent"
        )

    identity_confidence = (
        "high"
        if is_sequence_bearing and source_type in {"cds_candidate", "cds_feature"}
        else "medium"
    )
    if selected.get("resolved_sequence_type") == "derived_variant_protein":
        identity_confidence = "high"

    selected_kind = "protein" if source_type == "protein" else "dna"
    selected_role = (
        "protein"
        if selected_kind == "protein"
        else "user_provided"
        if selected.get("record_role") == "user_provided"
        else "cds"
    )
    record_role = str(selected.get("record_role") or (
        "protein" if selected_kind == "protein" else "feature"
    ))
    source_accession, source_accession_version = _accession_parts(
        selected.get("source_accession")
    )
    identity = {
        "schema_version": "sequence_identity.v3",
        "requested_target": requested_target,
        "requested_variant": variant,
        "selected_sequence": {
            "kind": selected_kind,
            "role": selected_role,
            "length": len(sequence),
            "sha256": _sha256(sequence) if has_sequence else "",
        },
        "source": {
            "database": source_database,
            "accession": source_accession,
            "accession_version": source_accession_version,
            "record_role": record_role,
        },
        "selection_status": "pending",
        "requires_sequence_confirmation": requires_sequence_confirmation,
        "warnings": identity_warnings,
        "derivation": selected.get("derivation"),
        "protein_reference": protein_reference,
    }
    identity = SequenceIdentityV3.model_validate(identity).model_dump(mode="json")
    _write_json(output_identity, identity)
    identity_artifact_path = _review_artifact_path(output_identity)
    identity_artifact_sha256 = _file_sha256(output_identity)
    exact_source_accession = source_accession_version or source_accession
    if not exact_source_accession:
        raise ValueError("selected sequence identity requires a source accession")

    output_files = {
        "identity": output_identity,
        "candidates": output_candidates,
        "review_payload": output_review_payload,
    }
    if output_fasta and has_sequence:
        header = (
            f"{gene_slug}|{variant}|source:{exact_source_accession}|"
            f"{selected.get('resolved_sequence_type')}"
        )
        _write_fasta(output_fasta, header, sequence)
        output_files["fasta"] = output_fasta

    review_artifacts = dict(output_files)
    review_artifacts["identity"] = identity_artifact_path
    review_contract = _review_contract_binding("final_identity_approval")
    review_payload = {
        "decision": "requires_review",
        "review_type": "sequence_selection",
        "review_contract_required": True,
        "review_contract_id": review_contract["contract_id"],
        "review_contract": review_contract,
        "interaction_contract": review_contract,
        **identity,
        "sequence_identity": {
            "schema_version": "sequence_identity.v3",
            "artifact_path": identity_artifact_path,
            "artifact_sha256": identity_artifact_sha256,
            "selected_sequence_sha256": identity["selected_sequence"]["sha256"],
            "source_accession": exact_source_accession,
            "requested_target": requested_target,
        },
        "recommended_candidate": _brief(selected),
        "candidates": review_candidates,
        "artifacts": review_artifacts,
        "identity_confidence": identity_confidence,
        "selection_reason": selection_reason,
        "selected_candidate_id": selected.get("candidate_id"),
        "resolved_sequence_type": selected.get("resolved_sequence_type"),
    }
    if selected.get("verified_uploaded_input") is True:
        review_payload["uploaded_input_provenance"] = {
            "schema_version": "uploaded_input_identity_lineage.v1",
            "input_inventory": input_inventory_binding,
            "source_key": selected.get("source_key"),
            "source_record_id": selected.get("source_record_id"),
            "source_file_sha256": selected.get("source_file_sha256"),
            "source_size_bytes": selected.get("source_size_bytes"),
            "sequence_sha256": "sha256:" + _candidate_sequence_sha256(selected),
            "semantic_contract_ref": selected.get("semantic_contract_ref"),
            "semantic_assignments_sha256": selected.get(
                "semantic_assignments_sha256"
            ),
        }
    _write_json(
        output_review_payload,
        _bind_candidate_selection_interaction(review_payload),
    )

    artifact_roles = {
        "identity": "sequence_identity",
        "candidates": "sequence_candidates",
        "review_payload": "sequence_review_payload",
        "fasta": "reference_fasta",
    }
    output_artifacts = [
        {
            "role": artifact_roles[key],
            "path": str(Path(output_files[key]).expanduser().resolve()),
            "sha256": f"sha256:{_file_sha256(output_files[key])}",
        }
        for key in ("identity", "candidates", "review_payload", "fasta")
    ]

    return {
        "status": "success",
        "summary": (
            f"Resolved {variant} using {source_database} "
            f"{exact_source_accession} as {selected.get('resolved_sequence_type')}"
        ),
        "output_files": output_files,
        "output_artifacts": output_artifacts,
        "metrics": {
            "identity_confidence": identity_confidence,
            "sequence_length": len(sequence),
            "candidate_count": len(ranked),
            "requires_user_confirmation": requires_user_confirmation,
            "requires_sequence_confirmation": requires_sequence_confirmation,
        },
        "selected_candidate": _brief(selected),
        "next_review": {
            "tool": "request_expert_review",
            "review_type": "sequence_selection",
            "data": review_payload,
            "instruction": (
                "Pass next_review.data unchanged as request_expert_review.data; "
                "do not rename, nest, reconstruct, or truncate sequence_identity, "
                "candidates, or artifacts."
            ),
        },
        "error": None,
    }


class _ArgFailure(Exception):
    """Represent argparse failures as structured JSON instead of bare usage."""


class _StructuredParser(argparse.ArgumentParser):
    def error(self, message):  # noqa: D102
        raise _ArgFailure(message)


def main() -> int:
    parser = _StructuredParser(
        description="Resolve multi-source sequence identity evidence",
        allow_abbrev=False,
    )
    parser.add_argument("--requested-target", "--target", dest="requested_target", default="")
    parser.add_argument("--requested-variant", "--variant", dest="requested_variant", default="")
    # Accept --gene-name as a compatibility alias for --gene-slug.
    parser.add_argument("--gene-slug", "--gene", "--gene-name", dest="gene_slug", default="")
    parser.add_argument("--uniprot-results", "--uniprot-json", dest="uniprot_results", default="")
    parser.add_argument("--ncbi-gene-results", "--ncbi-gene-json", dest="ncbi_gene_results", default="")
    parser.add_argument(
        "--ncbi-nucleotide-results",
        "--ncbi-results",
        "--ncbi-nucleotide-json",
        dest="ncbi_nucleotide_results",
        default="",
    )
    parser.add_argument(
        "--ena-nucleotide-results",
        "--ena-results",
        "--ena-nucleotide-json",
        dest="ena_nucleotide_results",
        action="append",
        default=None,
        help=(
            "Path to an ENA fetched-results JSON artifact; repeat once per "
            "bounded recovery fetch so prior attempted accessions are retained"
        ),
    )
    parser.add_argument(
        "--ena-metadata-results",
        dest="ena_metadata_results",
        default="",
        help=(
            "Optional target-bound ENA metadata ranking used only for bounded "
            "agent recovery after a fetched accession is excluded"
        ),
    )
    parser.add_argument(
        "--input-inventory",
        default="",
        help=(
            "Optional semantically classified input_inventory.v2 produced by "
            "uploaded-input-inspection"
        ),
    )
    parser.add_argument(
        "--expected-input-inventory-sha256",
        default="",
        help="Optional exact SHA-256 binding for --input-inventory",
    )
    parser.add_argument("--output-fasta", default="")
    # When --output-dir is supplied, derive the conventional output names.
    parser.add_argument("--output-dir", dest="output_dir", default="")
    parser.add_argument("--output-identity", default="")
    parser.add_argument("--output-candidates", default="")
    parser.add_argument("--output-review-payload", "--output-review", dest="output_review_payload", default="")
    parser.add_argument(
        "--resolution-mode",
        choices=sorted(_RESOLUTION_MODES),
        default=_RESOLUTION_MODE_LEGACY,
    )
    parser.add_argument("--selected-accession", default="")
    parser.add_argument("--selected-candidate-id", default="")
    try:
        args = parser.parse_args()
    except _ArgFailure as exc:
        # Return a structured, self-correctable argument error instead of
        # escalating a plain argparse usage failure to human review.
        print(json.dumps({
            "status": "error",
            "error_type": "bad_arguments",
            "error": (
                f"{exc} — Fix the arguments per 'valid_arguments' and retry; "
                "argument errors are self-correctable, do NOT escalate them to human review."
            ),
            "valid_arguments": {
                "--requested-target": "optional, e.g. \"EGFP\"",
                "--requested-variant": "optional, e.g. \"EGFP\"",
                "--gene-slug": "alias: --gene / --gene-name, e.g. egfp",
                "--uniprot-results": "path to uniprot search results JSON",
                "--ncbi-gene-results": "optional (skip when NCBI disabled)",
                "--ncbi-nucleotide-results": "optional (skip when NCBI disabled)",
                "--ena-nucleotide-results": (
                    "repeatable path to each ENA fetched-results JSON artifact"
                ),
                "--ena-metadata-results": (
                    "optional path to the original target-bound ENA metadata ranking"
                ),
                "--input-inventory": (
                    "optional path to a semantically classified input_inventory.v2"
                ),
                "--expected-input-inventory-sha256": (
                    "optional exact sha256: digest for --input-inventory"
                ),
                "--output-dir": "directory to derive the four output files into",
                "--output-identity": "required unless --output-dir given",
                "--output-candidates": "required unless --output-dir given",
                "--output-review-payload": "required unless --output-dir given",
                "--output-fasta": (
                    "optional explicit FASTA path; defaults to "
                    "{identity directory}/{gene slug}_reference.fasta"
                ),
                "--resolution-mode": (
                    "legacy, discovery_candidates, or selected_identity"
                ),
                "--selected-accession": "optional exact accession chosen by the user",
                "--selected-candidate-id": "optional exact candidate_id for multi-feature records",
            },
        }, ensure_ascii=False))
        return 2

    if not args.requested_target:
        args.requested_target = args.requested_variant or args.gene_slug
    if not args.gene_slug:
        args.gene_slug = _slugify(args.requested_target or args.requested_variant)

    # Derive conventional {directory}/{slug}_* output paths.
    if args.output_dir:
        slug = args.gene_slug or "gene"
        base = args.output_dir.rstrip("/")
        if not args.output_identity:
            args.output_identity = f"{base}/{slug}_sequence_identity.json"
        if not args.output_candidates:
            args.output_candidates = f"{base}/{slug}_sequence_candidates.json"
        if not args.output_review_payload:
            args.output_review_payload = f"{base}/{slug}_sequence_review_payload.json"
        if not args.output_fasta:
            args.output_fasta = f"{base}/{slug}_reference.fasta"
    missing = [
        name
        for name, value in (
            ("--output-identity", args.output_identity),
            ("--output-candidates", args.output_candidates),
            ("--output-review-payload", args.output_review_payload),
        )
        if not value
    ]
    if missing:
        print(json.dumps({
            "status": "error",
            "error_type": "bad_arguments",
            "error": (
                f"Missing required outputs: {', '.join(missing)}. Provide them explicitly "
                "or pass --output-dir together with --gene-slug to derive them. Retry with "
                "corrected arguments; do NOT escalate argument errors to human review."
            ),
        }, ensure_ascii=False))
        return 2

    # A sequence-bearing identity is not independently consumable unless the
    # exact selected bytes are available. Keep --output-fasta for explicit
    # naming, but make the canonical adjacent reference FASTA deterministic so
    # an omitted optional flag cannot force downstream tools to reinterpret a
    # whole provider record.
    if not args.output_fasta:
        identity_dir = os.path.dirname(os.path.abspath(args.output_identity))
        args.output_fasta = os.path.join(
            identity_dir,
            f"{args.gene_slug or 'gene'}_reference.fasta",
        )

    try:
        result = resolve_multisource_identity(
            requested_target=args.requested_target,
            requested_variant=args.requested_variant,
            gene_slug=args.gene_slug or _slugify(args.requested_target),
            uniprot_results=args.uniprot_results,
            ncbi_gene_results=args.ncbi_gene_results,
            ncbi_nucleotide_results=args.ncbi_nucleotide_results,
            ena_nucleotide_results=args.ena_nucleotide_results or [],
            ena_metadata_results=args.ena_metadata_results,
            input_inventory=args.input_inventory,
            expected_input_inventory_sha256=(
                args.expected_input_inventory_sha256
            ),
            output_fasta=args.output_fasta,
            output_identity=args.output_identity,
            output_candidates=args.output_candidates,
            output_review_payload=args.output_review_payload,
            resolution_mode=args.resolution_mode,
            selected_accession=args.selected_accession,
            selected_candidate_id=args.selected_candidate_id,
        )
    except Exception as exc:
        result = {
            "status": "error",
            "error": str(exc),
            "fallback_allowed": False,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") in {
        "success",
        "requires_review",
        "requires_input",
    } else 1


if __name__ == "__main__":
    raise SystemExit(main())
