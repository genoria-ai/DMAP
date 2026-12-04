#!/usr/bin/env python3
"""Propose a verified cloning junction from one exact resolved vector record.

The proposal is target-independent.  A versioned profile may describe a
supported vector's expression orientation, cloning interval, frame assumptions,
and selection evidence, but every claim is revalidated against the exact bases
and annotations in ``resolved_vector.v1`` before it becomes executable.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any


SCHEMA_VERSION = "vector_junction_proposal.v1"
EXPLICIT_DECISION_SCHEMA_VERSION = "vector_junction_decision.v1"
DEFAULT_CATALOG = (
    Path(__file__).resolve().parent.parent
    / "references"
    / "junction_profiles.v1.json"
)
_INTERACTION_CONTRACT_PATH = (
    Path(__file__).resolve().parent.parent
    / "contracts"
    / "vector_interactions.v1.json"
)
_INTERACTION_CONTRACT_RELATIVE_PATH = (
    "skills/vector-assembly-design/contracts/vector_interactions.v1.json"
)
_INTERACTION_CONTRACT_ID = "vector-assembly-design.interactions.v1"
RESTRICTION_SITES = {
    "BamHI": "GGATCC",
    "BbsI": "GAAGAC",
    "BpiI": "GAAGAC",
    "BsaI": "GGTCTC",
    "BsmBI": "CGTCTC",
    "EcoRI": "GAATTC",
    "HindIII": "AAGCTT",
    "KpnI": "GGTACC",
    "NcoI": "CCATGG",
    "NdeI": "CATATG",
    "NheI": "GCTAGC",
    "NotI": "GCGGCCGC",
    "SalI": "GTCGAC",
    "SmaI": "CCCGGG",
    "XbaI": "TCTAGA",
    "XhoI": "CTCGAG",
}
DNA_COMPLEMENT = str.maketrans("ACGT", "TGCA")


def _input_contract_binding(interaction_id: str) -> dict[str, str]:
    content = _INTERACTION_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _INTERACTION_CONTRACT_ID
        or payload.get("owner_skill") != "vector-assembly-design"
        or interaction_id not in (payload.get("interactions") or {})
    ):
        raise ValueError("vector_interaction_contract_invalid")
    return {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _INTERACTION_CONTRACT_ID,
        "interaction_id": interaction_id,
        "owner_skill": "vector-assembly-design",
        "path": _INTERACTION_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }


def _sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _sha256_sequence(sequence: str) -> str:
    return _sha256_bytes(sequence.encode("ascii"))


def _payload_sha256(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return _sha256_bytes(canonical)


def _semantic_payload_sha256(payload: dict[str, Any]) -> str:
    stable = dict(payload)
    stable.pop("artifact", None)
    stable.pop("output_artifacts", None)
    return _payload_sha256(stable)


def _reverse_complement(sequence: str) -> str:
    return sequence.translate(DNA_COMPLEMENT)[::-1]


def _minimal_rotation(sequence: str) -> str:
    if not sequence:
        return ""
    doubled = sequence + sequence
    length = len(sequence)
    left, right, offset = 0, 1, 0
    while left < length and right < length and offset < length:
        a = doubled[left + offset]
        b = doubled[right + offset]
        if a == b:
            offset += 1
            continue
        if a > b:
            left += offset + 1
            if left <= right:
                left = right + 1
        else:
            right += offset + 1
            if right <= left:
                right = left + 1
        offset = 0
    start = min(left, right)
    return doubled[start : start + length]


def _canonical_circular_sha256(sequence: str) -> str:
    forward = _minimal_rotation(sequence)
    reverse = _minimal_rotation(_reverse_complement(sequence))
    return _sha256_sequence(min(forward, reverse))


def _strict_json(path: Path) -> dict[str, Any]:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate_json_key:{key}")
            result[key] = value
        return result

    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle, object_pairs_hook=reject_duplicates)
    if not isinstance(payload, dict):
        raise ValueError(f"json_object_required:{path}")
    return payload


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _normalized_sequence(value: Any) -> str:
    sequence = re.sub(r"\s+", "", str(value or "")).upper()
    if not sequence or set(sequence) - set("ACGT"):
        raise ValueError("resolved_vector_sequence_must_be_exact_acgt")
    return sequence


def _resolved_record(path: Path) -> tuple[dict[str, Any], str]:
    payload = _strict_json(path)
    if (
        payload.get("schema_version") != "resolved_vector.v1"
        or payload.get("status") != "success"
        or payload.get("resolution_state") != "resolved"
    ):
        raise ValueError("resolved_vector_not_ready")
    record = payload.get("selected_record")
    if not isinstance(record, dict):
        raise ValueError("resolved_vector_selected_record_missing")
    sequence = _normalized_sequence(record.get("sequence"))
    if str(record.get("topology") or "").casefold() != "circular":
        raise ValueError("resolved_vector_must_be_circular")
    if int(record.get("length_bp") or 0) != len(sequence):
        raise ValueError("resolved_vector_length_conflict")
    if record.get("sequence_sha256") != _sha256_sequence(sequence):
        raise ValueError("resolved_vector_sequence_sha256_conflict")
    canonical = _canonical_circular_sha256(sequence)
    declared_canonical = str(record.get("canonical_circular_sha256") or "")
    if declared_canonical and declared_canonical != canonical:
        raise ValueError("resolved_vector_canonical_sha256_conflict")
    return record, sequence


def _profiles(catalog: dict[str, Any]) -> list[dict[str, Any]]:
    if catalog.get("schema_version") != "vector_junction_profiles.v1":
        raise ValueError("junction_profile_catalog_schema_invalid")
    values = catalog.get("profiles")
    if not isinstance(values, list):
        raise ValueError("junction_profile_catalog_profiles_missing")
    return [item for item in values if isinstance(item, dict)]


def _select_profile(
    profiles: list[dict[str, Any]],
    *,
    profile_id: str,
    canonical_sha256: str,
) -> dict[str, Any] | None:
    matching: list[dict[str, Any]] = []
    for profile in profiles:
        identity = profile.get("vector_identity")
        identity = identity if isinstance(identity, dict) else {}
        if profile_id and str(profile.get("profile_id") or "") != profile_id:
            continue
        if identity.get("canonical_circular_sha256") != canonical_sha256:
            continue
        if profile.get("status") != "supported":
            continue
        matching.append(profile)
    if len(matching) > 1:
        raise ValueError("multiple_junction_profiles_match_exact_molecule")
    return matching[0] if matching else None


def _feature_matches(
    feature: dict[str, Any], *, feature_type: str, label: str
) -> bool:
    return (
        str(feature.get("type") or "").casefold() == feature_type.casefold()
        and str(feature.get("label") or "").casefold() == label.casefold()
    )


def _source_orientation_feature(
    features: list[dict[str, Any]], evidence: dict[str, Any]
) -> dict[str, Any] | None:
    feature_type = str(evidence.get("type") or "")
    label = str(evidence.get("label") or "")
    matches = [
        feature
        for feature in features
        if _feature_matches(feature, feature_type=feature_type, label=label)
    ]
    # A trusted alternate provider may expose the exact circular molecule as
    # FASTA without annotations.  Whole-molecule canonical and oriented hashes
    # still prove the representation; annotations strengthen that proof when
    # present but are not allowed to block an otherwise exact fallback.
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("orientation_feature_not_unique_in_resolved_record")
    observed = dict(matches[0])
    if not isinstance(observed.get("start"), int) or not isinstance(
        observed.get("end"), int
    ):
        raise ValueError("orientation_feature_coordinates_missing")
    return observed


def _oriented_feature(
    feature: dict[str, Any],
    length: int,
    transform: str,
    rotation_offset_bp: int = 0,
) -> dict[str, Any]:
    result = dict(feature)
    start = feature.get("start")
    end = feature.get("end")
    if transform == "reverse_complement":
        if isinstance(start, int) and isinstance(end, int):
            start, end = length - end, length - start
        strand = feature.get("strand")
        if isinstance(strand, int):
            result["strand"] = -strand
    if isinstance(start, int) and isinstance(end, int):
        result["start"] = (start - rotation_offset_bp) % length
        result["end"] = (end - rotation_offset_bp) % length
    return result


def _rotate_left(sequence: str, offset: int) -> str:
    if not sequence:
        return ""
    offset %= len(sequence)
    return sequence[offset:] + sequence[:offset]


def _reference_oriented_representation(
    source_sequence: str,
    *,
    representation: dict[str, Any],
    junction: dict[str, Any],
) -> tuple[str, int, str]:
    """Align any circularly equivalent provider record to the frozen profile.

    Providers may rotate a circular record or emit the opposite strand.  The
    canonical molecule hash proves equivalence, while the complete oriented
    sequence hash proves the exact transform and coordinate origin used by the
    reviewed junction profile.
    """

    expected_hash = str(representation.get("oriented_sequence_sha256") or "")
    site_5 = str(junction.get("site_5") or "")
    expected_site_5 = junction.get("expected_site_5_position_0_based")
    if not expected_hash or not isinstance(expected_site_5, int) or isinstance(
        expected_site_5, bool
    ):
        raise ValueError("junction_profile_reference_representation_missing")

    matches: list[tuple[str, int, str]] = []
    for transform, candidate in (
        ("none", source_sequence),
        ("reverse_complement", _reverse_complement(source_sequence)),
    ):
        hit = _site_hit(candidate, site_5)
        for observed_site_5 in hit["positions_0_based"]:
            rotation = (int(observed_site_5) - expected_site_5) % len(candidate)
            oriented = _rotate_left(candidate, rotation)
            if _sha256_sequence(oriented) == expected_hash:
                matches.append((transform, rotation, oriented))
    unique = {
        (transform, rotation, oriented)
        for transform, rotation, oriented in matches
    }
    if len(unique) != 1:
        raise ValueError("junction_profile_oriented_representation_not_unique")
    return next(iter(unique))


def _site_hit(sequence: str, name: str) -> dict[str, Any]:
    motif = RESTRICTION_SITES.get(name)
    if not motif:
        raise ValueError(f"unsupported_profile_restriction_site:{name}")
    search_space = sequence + sequence[: len(motif) - 1]
    positions = list(
        dict.fromkeys(
            match.start()
            for match in re.finditer(f"(?={re.escape(motif)})", search_space)
            if match.start() < len(sequence)
        )
    )
    return {
        "site": name,
        "motif": motif,
        "hit_count": len(positions),
        "positions_0_based": positions,
    }


def _span_length(size: int, start: int, end: int) -> int:
    return end - start if start <= end else size - start + end


def _required_int(value: Any, error: str, *, minimum: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError(error)
    return value


def _required_bool(value: Any, error: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(error)
    return value


def _circular_slice(sequence: str, start: int, end: int) -> str:
    """Return a half-open slice from one exact circular representation."""

    if not sequence:
        return ""
    size = len(sequence)
    start %= size
    end %= size
    if start == end:
        return ""
    if start < end:
        return sequence[start:end]
    return sequence[start:] + sequence[:end]


def _explicit_site_hit(
    sequence: str,
    site: str,
    *,
    expected_position: int | None,
) -> dict[str, Any]:
    """Resolve a named restriction site or exact DNA motif on circular DNA."""

    label = str(site or "").strip()
    motif = RESTRICTION_SITES.get(label)
    if motif is None:
        motif = re.sub(r"\s+", "", label).upper()
        if not motif or set(motif) - set("ACGT"):
            raise ValueError(f"explicit_junction_site_invalid:{label}")
    if len(motif) >= len(sequence):
        raise ValueError("explicit_junction_site_must_be_shorter_than_vector")
    search_space = sequence + sequence[: len(motif) - 1]
    positions = list(
        dict.fromkeys(
            match.start()
            for match in re.finditer(f"(?={re.escape(motif)})", search_space)
            if match.start() < len(sequence)
        )
    )
    if not positions:
        raise ValueError(f"explicit_junction_site_not_found:{label}")
    if expected_position is None:
        if len(positions) != 1:
            raise ValueError(f"explicit_junction_site_position_required:{label}")
        selected = positions[0]
    else:
        if (
            isinstance(expected_position, bool)
            or not isinstance(expected_position, int)
            or not 0 <= expected_position < len(sequence)
        ):
            raise ValueError(f"explicit_junction_site_position_invalid:{label}")
        if expected_position not in positions:
            raise ValueError(f"explicit_junction_site_position_conflict:{label}")
        selected = expected_position
    return {
        "site": label,
        "motif": motif,
        "hit_count": len(positions),
        "positions_0_based": positions,
        "selected_position_0_based": selected,
        "start": selected,
        "end": (selected + len(motif)) % len(sequence),
        "length": len(motif),
        "selection_verified": True,
    }


def _explicit_junction_evidence(
    sequence: str,
    *,
    junction_mode: str,
    site_5: str = "",
    site_3: str = "",
    site_5_position: int | None = None,
    site_3_position: int | None = None,
    junction_start: int | None = None,
    junction_end: int | None = None,
    arm_length_bp: int = 20,
    primer_length_bp: int = 24,
) -> dict[str, Any]:
    """Validate a reviewed junction and derive immutable sequence evidence."""

    if not 15 <= arm_length_bp <= 20:
        raise ValueError("explicit_junction_arm_length_out_of_range")
    if not 18 <= primer_length_bp <= 60:
        raise ValueError("explicit_junction_primer_length_out_of_range")
    size = len(sequence)
    if not size:
        raise ValueError("resolved_vector_sequence_empty")

    mode = str(junction_mode or "").strip()
    if mode == "restriction_sites":
        if junction_start is not None or junction_end is not None:
            raise ValueError("explicit_junction_modes_are_mutually_exclusive")
        hit_5 = _explicit_site_hit(
            sequence,
            site_5,
            expected_position=site_5_position,
        )
        hit_3 = _explicit_site_hit(
            sequence,
            site_3,
            expected_position=site_3_position,
        )
        interval_start = int(hit_5["start"])
        interval_end = int(hit_3["end"])
        site_hits = [hit_5, hit_3]
        method = "explicit_restriction_site_interval"
    elif mode == "coordinates":
        if site_5 or site_3 or site_5_position is not None or site_3_position is not None:
            raise ValueError("explicit_junction_modes_are_mutually_exclusive")
        if (
            isinstance(junction_start, bool)
            or isinstance(junction_end, bool)
            or not isinstance(junction_start, int)
            or not isinstance(junction_end, int)
            or not 0 <= junction_start < size
            or not 0 <= junction_end < size
        ):
            raise ValueError(f"explicit_junction_coordinates_out_of_range:0-{size - 1}")
        interval_start = junction_start
        interval_end = junction_end
        site_hits = [
            {
                "site": "junction_start",
                "motif": "",
                "hit_count": 1,
                "positions_0_based": [junction_start],
                "selected_position_0_based": junction_start,
                "start": junction_start,
                "end": junction_start,
                "length": 0,
                "selection_verified": True,
            },
            {
                "site": "junction_end",
                "motif": "",
                "hit_count": 1,
                "positions_0_based": [junction_end],
                "selected_position_0_based": junction_end,
                "start": junction_end,
                "end": junction_end,
                "length": 0,
                "selection_verified": True,
            },
        ]
        method = "explicit_coordinate_interval"
    else:
        raise ValueError("explicit_junction_mode_invalid")

    removed = (
        ""
        if interval_start == interval_end
        else _circular_slice(sequence, interval_start, interval_end)
    )
    linearized = sequence[interval_end:] + sequence[:interval_start]
    left_arm = _circular_slice(
        sequence,
        interval_start - arm_length_bp,
        interval_start,
    )
    right_arm = _circular_slice(
        sequence,
        interval_end,
        interval_end + arm_length_bp,
    )
    forward_primer = _circular_slice(
        sequence,
        interval_end,
        interval_end + primer_length_bp,
    )
    reverse_primer = _reverse_complement(
        _circular_slice(
            sequence,
            interval_start - primer_length_bp,
            interval_start,
        )
    )
    return {
        "definition_mode": mode,
        "method": method,
        "site_5": str(site_hits[0]["site"]),
        "site_3": str(site_hits[1]["site"]),
        "site_5_position_0_based": int(site_hits[0]["start"]),
        "site_3_position_0_based": int(site_hits[1]["start"]),
        "interval_start_0_based": interval_start,
        "interval_end_0_based": interval_end,
        "removed_length_bp": len(removed),
        "removed_sequence_sha256": _sha256_sequence(removed),
        "site_hits": site_hits,
        "arm_length_bp": arm_length_bp,
        "primer_length_bp": primer_length_bp,
        "homology_arms": {
            "left": {
                "sequence": left_arm,
                "length_bp": len(left_arm),
                "sequence_sha256": _sha256_sequence(left_arm),
            },
            "right": {
                "sequence": right_arm,
                "length_bp": len(right_arm),
                "sequence_sha256": _sha256_sequence(right_arm),
            },
        },
        "linearization": {
            "linearized_length_bp": len(linearized),
            "linearized_sequence_sha256": _sha256_sequence(linearized),
            "cut_positions_0_based": (
                [interval_start]
                if interval_start == interval_end
                else [interval_end, interval_start]
            ),
            "forward_primer": {
                "sequence": forward_primer,
                "sequence_sha256": _sha256_sequence(forward_primer),
            },
            "reverse_primer": {
                "sequence": reverse_primer,
                "sequence_sha256": _sha256_sequence(reverse_primer),
            },
        },
    }


def propose_explicit(
    *,
    resolved_vector: Path,
    decision_output: Path,
    junction_mode: str,
    expression_host: str,
    use_case: str,
    n_terminal_tag: bool,
    c_terminal_tag: bool,
    bases_before_insert: int,
    expect_insert_start: bool,
    expect_insert_stop: bool,
    selection_marker: str,
    plate_antibiotic: str,
    plate_antibiotic_concentration_ug_ml: float,
    selection_confirmation_basis: str,
    selection_evidence_reference: str,
    site_5: str = "",
    site_3: str = "",
    site_5_position: int | None = None,
    site_3_position: int | None = None,
    junction_start: int | None = None,
    junction_end: int | None = None,
    arm_length_bp: int = 20,
    primer_length_bp: int = 24,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Create a receipt and proposal from one structured user confirmation."""

    record, sequence = _resolved_record(resolved_vector)
    resolved_payload = _strict_json(resolved_vector)
    host = str(expression_host or "").strip()
    case = str(use_case or "").strip()
    if not host or not case:
        raise ValueError("explicit_junction_host_and_use_case_required")
    if (
        isinstance(bases_before_insert, bool)
        or not isinstance(bases_before_insert, int)
        or bases_before_insert < 0
    ):
        raise ValueError("explicit_junction_bases_before_insert_invalid")
    if bases_before_insert % 3:
        raise ValueError("explicit_junction_frame_offset_nonzero")
    for value, error in (
        (n_terminal_tag, "explicit_junction_n_terminal_tag_invalid"),
        (c_terminal_tag, "explicit_junction_c_terminal_tag_invalid"),
        (expect_insert_start, "explicit_junction_expect_insert_start_invalid"),
        (expect_insert_stop, "explicit_junction_expect_insert_stop_invalid"),
    ):
        _required_bool(value, error)
    marker = str(selection_marker or "").strip()
    antibiotic = str(plate_antibiotic or "").strip()
    evidence_reference = str(selection_evidence_reference or "").strip()
    if not marker or not antibiotic or not evidence_reference:
        raise ValueError("explicit_junction_selection_evidence_incomplete")
    if (
        isinstance(plate_antibiotic_concentration_ug_ml, bool)
        or not isinstance(plate_antibiotic_concentration_ug_ml, (int, float))
        or plate_antibiotic_concentration_ug_ml <= 0
    ):
        raise ValueError("explicit_junction_plate_concentration_invalid")
    confirmation_basis = str(selection_confirmation_basis or "").strip()
    if confirmation_basis not in {
        "vector_map",
        "resolved_vector_record",
        "user_confirmed",
    }:
        raise ValueError("explicit_junction_selection_confirmation_basis_invalid")

    junction = _explicit_junction_evidence(
        sequence,
        junction_mode=junction_mode,
        site_5=site_5,
        site_3=site_3,
        site_5_position=site_5_position,
        site_3_position=site_3_position,
        junction_start=junction_start,
        junction_end=junction_end,
        arm_length_bp=arm_length_bp,
        primer_length_bp=primer_length_bp,
    )
    resolved_binding = {
        "schema_version": "resolved_vector.v1",
        "path": str(resolved_vector.resolve()),
        "sha256": _sha256_file(resolved_vector),
        "payload_sha256": _semantic_payload_sha256(resolved_payload),
        "candidate_id": str(record.get("candidate_id") or ""),
        "name": str(record.get("name") or ""),
        "length_bp": len(sequence),
        "topology": "circular",
        "source_sequence_sha256": _sha256_sequence(sequence),
        "canonical_circular_sha256": _canonical_circular_sha256(sequence),
    }
    frame = {
        "n_terminal_tag": n_terminal_tag,
        "c_terminal_tag": c_terminal_tag,
        "bases_before_insert": bases_before_insert,
        "frame_offset_bp": bases_before_insert % 3,
        "expect_insert_start": expect_insert_start,
        "expect_insert_stop": expect_insert_stop,
        "upstream_frame_feature": {
            "type": "reviewed_boundary",
            "label": "explicit user-confirmed frame origin",
            "start": (
                junction["interval_start_0_based"] - bases_before_insert
            )
            % len(sequence),
            "end": junction["interval_start_0_based"],
            "strand": 1,
            "evidence_source": "structured_vector_configuration_review",
        },
        "rationale": (
            "Frame and tag assumptions were explicitly confirmed through the "
            "structured vector-configuration review."
        ),
    }
    selection = {
        "marker_gene": marker,
        "antibiotic": antibiotic,
        "working_plate_concentration_ug_ml": float(
            plate_antibiotic_concentration_ug_ml
        ),
        "confirmation_basis": confirmation_basis,
        "working_concentration_basis": confirmation_basis,
        "evidence_reference": evidence_reference,
    }
    immutable_configuration = {
        "resolved_vector": resolved_binding,
        "context": {"expression_host": host, "use_case": case},
        "junction": junction,
        "frame_assumptions": frame,
        "selection": selection,
    }
    configuration_sha256 = _payload_sha256(immutable_configuration)
    proposal_id = "explicit_config_" + configuration_sha256.split(":", 1)[1][:16]
    decision = {
        "status": "confirmed",
        "schema_version": EXPLICIT_DECISION_SCHEMA_VERSION,
        "decision_owner": "user",
        "source_route": "explicit_reviewed_configuration",
        "selection_required": False,
        "confirmation": {
            "mode": "structured_review_response",
            "machine_json_authored_by": "vector-assembly-design",
            "free_text_json_accepted": False,
        },
        "decision_id": proposal_id,
        "configuration_sha256": configuration_sha256,
        **immutable_configuration,
    }
    _atomic_json(decision_output, decision)
    decision_artifact = {
        "role": "vector_junction_decision",
        "schema_version": EXPLICIT_DECISION_SCHEMA_VERSION,
        "path": str(decision_output.resolve()),
        "sha256": _sha256_file(decision_output),
        "payload_sha256": _semantic_payload_sha256(decision),
    }
    proposal = {
        "status": "success",
        "schema_version": SCHEMA_VERSION,
        "proposal_source": "explicit_reviewed_configuration",
        "profile_id": proposal_id,
        "explicit_junction_decision": decision_artifact,
        "resolved_vector": resolved_binding,
        "representation": {
            "transform": "none",
            "rotation_offset_bp": 0,
            "reason": (
                "The reviewed coordinates apply to the exact resolved-vector "
                "representation without strand or origin changes."
            ),
            "source_matches_profile_reference": None,
            "source_orientation_feature": None,
            "oriented_orientation_feature": None,
            "oriented_sequence_sha256": _sha256_sequence(sequence),
        },
        "junction": junction,
        "frame_assumptions": frame,
        "applicability": {
            "expression_hosts": [host],
            "use_cases": [case],
        },
        "selection": selection,
        "evidence": [
            {
                "source": "structured_vector_configuration_review",
                "reference": evidence_reference,
                "decision_artifact_sha256": decision_artifact["sha256"],
            }
        ],
        "design_command": {
            "junction_proposal_argument": "--junction-proposal",
            "manual_sites_required": False,
            "manual_coordinates_required": False,
        },
        "review": {
            "review_type": "vector_frame_review",
            "selection_mode": "single_explicit_verified_proposal",
            "requires_expert_review": True,
            "user_must_not_retype_coordinates": True,
        },
    }
    return decision, proposal


def propose(
    *,
    resolved_vector: Path,
    profile_catalog: Path,
    profile_id: str = "",
) -> dict[str, Any]:
    record, source_sequence = _resolved_record(resolved_vector)
    canonical_sha256 = _canonical_circular_sha256(source_sequence)
    catalog = _strict_json(profile_catalog)
    profile = _select_profile(
        _profiles(catalog),
        profile_id=profile_id,
        canonical_sha256=canonical_sha256,
    )
    if profile is None:
        input_contract = _input_contract_binding("private_vector_configuration")
        return {
            "status": "requires_input",
            "schema_version": SCHEMA_VERSION,
            "reason": "No reviewed junction profile supports this exact vector molecule.",
            "resolution_state": "unsupported_vector_profile",
            "decision_owner": "agent_or_user",
            "missing_inputs": ["private_vector_configuration"],
            "input_contract_required": True,
            "input_contract_id": input_contract["contract_id"],
            "input_contract": input_contract,
            "next_steps": [
                "Resolve another supported vector recommendation",
                "Provide exact reviewed cloning sites",
                "Provide a map/profile for a private or modified vector",
            ],
            "resolved_vector": {
                "path": str(resolved_vector.resolve()),
                "sha256": _sha256_file(resolved_vector),
                "canonical_circular_sha256": canonical_sha256,
            },
        }

    identity = profile["vector_identity"]
    if _required_int(
        identity.get("length_bp"),
        "junction_profile_vector_length_invalid",
        minimum=1,
    ) != len(source_sequence):
        raise ValueError("junction_profile_vector_length_conflict")

    raw_features = record.get("feature_summary")
    features = [item for item in raw_features or [] if isinstance(item, dict)]
    representation = profile.get("representation")
    representation = representation if isinstance(representation, dict) else {}
    junction = profile.get("junction")
    junction = junction if isinstance(junction, dict) else {}
    orientation_evidence = representation.get("source_orientation_feature")
    if not isinstance(orientation_evidence, dict):
        raise ValueError("junction_profile_orientation_evidence_missing")
    source_orientation_feature = _source_orientation_feature(
        features,
        orientation_evidence,
    )
    transform, rotation_offset_bp, oriented_sequence = (
        _reference_oriented_representation(
            source_sequence,
            representation=representation,
            junction=junction,
        )
    )
    oriented_features = [
        _oriented_feature(
            feature,
            len(source_sequence),
            transform,
            rotation_offset_bp,
        )
        for feature in features
    ]
    oriented_orientation_feature = (
        _oriented_feature(
            source_orientation_feature,
            len(source_sequence),
            transform,
            rotation_offset_bp,
        )
        if source_orientation_feature is not None
        else None
    )
    expected_oriented_strand = orientation_evidence.get("expected_oriented_strand")
    if expected_oriented_strand is None:
        reference_transform = str(representation.get("transform") or "none")
        reference_source_strand = orientation_evidence.get("expected_strand")
        if isinstance(reference_source_strand, int) and not isinstance(
            reference_source_strand, bool
        ):
            expected_oriented_strand = (
                -reference_source_strand
                if reference_transform == "reverse_complement"
                else reference_source_strand
            )
    if (
        oriented_orientation_feature is not None
        and isinstance(expected_oriented_strand, int)
        and not isinstance(expected_oriented_strand, bool)
        and oriented_orientation_feature.get("strand") != expected_oriented_strand
    ):
        raise ValueError("orientation_feature_strand_conflict")

    site_5 = str(junction.get("site_5") or "")
    site_3 = str(junction.get("site_3") or "")
    hit_5 = _site_hit(oriented_sequence, site_5)
    hit_3 = _site_hit(oriented_sequence, site_3)
    if hit_5["hit_count"] != 1 or hit_3["hit_count"] != 1:
        raise ValueError("junction_profile_site_uniqueness_conflict")
    position_5 = int(hit_5["positions_0_based"][0])
    position_3 = int(hit_3["positions_0_based"][0])
    expected_site_5 = _required_int(
        junction.get("expected_site_5_position_0_based"),
        "junction_profile_site_5_position_invalid",
    )
    expected_site_3 = _required_int(
        junction.get("expected_site_3_position_0_based"),
        "junction_profile_site_3_position_invalid",
    )
    if position_5 != expected_site_5:
        raise ValueError("junction_profile_site_5_position_conflict")
    if position_3 != expected_site_3:
        raise ValueError("junction_profile_site_3_position_conflict")
    interval_end = (position_3 + len(str(hit_3["motif"]))) % len(oriented_sequence)
    removed_length = _span_length(len(oriented_sequence), position_5, interval_end)
    if removed_length != _required_int(
        junction.get("expected_removed_length_bp"),
        "junction_profile_removed_length_invalid",
    ):
        raise ValueError("junction_profile_removed_length_conflict")

    frame = profile.get("frame_assumptions")
    frame = frame if isinstance(frame, dict) else {}
    frame_feature_evidence = frame.get("upstream_frame_feature")
    if not isinstance(frame_feature_evidence, dict):
        raise ValueError("junction_profile_frame_feature_missing")
    expected_frame_start = _required_int(
        frame_feature_evidence.get("expected_oriented_start_0_based"),
        "junction_profile_frame_feature_start_invalid",
    )
    frame_label_matches = [
        feature
        for feature in oriented_features
        if _feature_matches(
            feature,
            feature_type=str(frame_feature_evidence.get("type") or ""),
            label=str(frame_feature_evidence.get("label") or ""),
        )
    ]
    frame_matches = [
        feature
        for feature in frame_label_matches
        if feature.get("start") == expected_frame_start
    ]
    if not frame_label_matches:
        frame_matches = [
            {
                "type": str(frame_feature_evidence.get("type") or ""),
                "label": str(frame_feature_evidence.get("label") or ""),
                "start": expected_frame_start,
                "end": (expected_frame_start + 3) % len(oriented_sequence),
                "strand": expected_oriented_strand,
                "evidence_source": "frozen_profile_for_exact_circular_molecule",
            }
        ]
    if len(frame_matches) != 1:
        raise ValueError("junction_profile_frame_feature_conflict")
    bases_before_insert = _span_length(
        len(oriented_sequence),
        int(frame_matches[0]["start"]),
        position_5,
    )
    if bases_before_insert != _required_int(
        frame.get("bases_before_insert"),
        "junction_profile_bases_before_insert_invalid",
    ):
        raise ValueError("junction_profile_frame_distance_conflict")
    if bases_before_insert % 3:
        raise ValueError("junction_profile_frame_offset_nonzero")

    selection = profile.get("selection")
    selection = selection if isinstance(selection, dict) else {}
    applicability = profile.get("applicability")
    applicability = applicability if isinstance(applicability, dict) else {}
    expression_hosts = applicability.get("expression_hosts")
    use_cases = applicability.get("use_cases")
    if (
        not isinstance(expression_hosts, list)
        or not expression_hosts
        or not all(isinstance(item, str) and item for item in expression_hosts)
        or not isinstance(use_cases, list)
        or not use_cases
        or not all(isinstance(item, str) and item for item in use_cases)
    ):
        raise ValueError("junction_profile_applicability_missing")
    evidence = profile.get("evidence")
    evidence = [item for item in evidence or [] if isinstance(item, dict)]
    return {
        "status": "success",
        "schema_version": SCHEMA_VERSION,
        "proposal_source": "versioned_junction_profile",
        "profile_id": str(profile.get("profile_id") or ""),
        "profile_catalog": {
            "path": str(profile_catalog.resolve()),
            "sha256": _sha256_file(profile_catalog),
            "version": str(catalog.get("catalog_version") or ""),
        },
        "resolved_vector": {
            "path": str(resolved_vector.resolve()),
            "sha256": _sha256_file(resolved_vector),
            "candidate_id": str(record.get("candidate_id") or ""),
            "name": str(record.get("name") or ""),
            "length_bp": len(source_sequence),
            "source_sequence_sha256": _sha256_sequence(source_sequence),
            "canonical_circular_sha256": canonical_sha256,
        },
        "representation": {
            "transform": transform,
            "rotation_offset_bp": rotation_offset_bp,
            "reason": str(representation.get("reason") or ""),
            "profile_reference_transform": str(
                representation.get("transform") or "none"
            ),
            "profile_reference_source_sequence_sha256": str(
                identity.get("source_sequence_sha256") or ""
            ),
            "source_matches_profile_reference": (
                identity.get("source_sequence_sha256")
                == _sha256_sequence(source_sequence)
            ),
            "source_orientation_feature": source_orientation_feature,
            "oriented_orientation_feature": oriented_orientation_feature,
            "oriented_sequence_sha256": _sha256_sequence(oriented_sequence),
        },
        "junction": {
            "method": str(junction.get("method") or ""),
            "site_5": site_5,
            "site_3": site_3,
            "site_5_position_0_based": position_5,
            "site_3_position_0_based": position_3,
            "interval_start_0_based": position_5,
            "interval_end_0_based": interval_end,
            "removed_length_bp": removed_length,
            "site_hits": [hit_5, hit_3],
            "arm_length_bp": int(junction.get("arm_length_bp") or 20),
            "primer_length_bp": int(junction.get("primer_length_bp") or 24),
        },
        "frame_assumptions": {
            "n_terminal_tag": _required_bool(
                frame.get("n_terminal_tag"),
                "junction_profile_n_terminal_tag_invalid",
            ),
            "c_terminal_tag": _required_bool(
                frame.get("c_terminal_tag"),
                "junction_profile_c_terminal_tag_invalid",
            ),
            "bases_before_insert": bases_before_insert,
            "frame_offset_bp": bases_before_insert % 3,
            "expect_insert_start": _required_bool(
                frame.get("expect_insert_start"),
                "junction_profile_expect_insert_start_invalid",
            ),
            "expect_insert_stop": _required_bool(
                frame.get("expect_insert_stop"),
                "junction_profile_expect_insert_stop_invalid",
            ),
            "upstream_frame_feature": frame_matches[0],
            "rationale": str(frame.get("rationale") or ""),
        },
        "applicability": {
            "expression_hosts": list(expression_hosts),
            "use_cases": list(use_cases),
        },
        "selection": selection,
        "evidence": evidence,
        "design_command": {
            "junction_proposal_argument": "--junction-proposal",
            "manual_sites_required": False,
            "manual_coordinates_required": False,
        },
        "review": {
            "review_type": "vector_frame_review",
            "selection_mode": "single_verified_proposal",
            "requires_expert_review": True,
            "user_must_not_retype_coordinates": True,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resolved-vector", required=True)
    parser.add_argument("--profile-catalog", default=str(DEFAULT_CATALOG))
    parser.add_argument("--profile-id", default="")
    parser.add_argument(
        "--junction-mode",
        choices=["restriction_sites", "coordinates"],
        default="",
        help=(
            "Use a structured user-confirmed junction instead of a versioned "
            "profile. This route also requires --output-decision and all "
            "frame, host, use-case, and selection fields."
        ),
    )
    parser.add_argument("--site-5", default="")
    parser.add_argument("--site-3", default="")
    parser.add_argument("--site-5-position", type=int)
    parser.add_argument("--site-3-position", type=int)
    parser.add_argument("--junction-start", type=int)
    parser.add_argument("--junction-end", type=int)
    parser.add_argument("--expression-host", default="")
    parser.add_argument("--use-case", default="")
    n_tag = parser.add_mutually_exclusive_group()
    n_tag.add_argument("--n-terminal-tag", action="store_true")
    n_tag.add_argument("--no-n-terminal-tag", action="store_true")
    c_tag = parser.add_mutually_exclusive_group()
    c_tag.add_argument("--c-terminal-tag", action="store_true")
    c_tag.add_argument("--no-c-terminal-tag", action="store_true")
    start = parser.add_mutually_exclusive_group()
    start.add_argument("--expect-insert-start", action="store_true")
    start.add_argument("--no-expect-insert-start", action="store_true")
    stop = parser.add_mutually_exclusive_group()
    stop.add_argument("--expect-insert-stop", action="store_true")
    stop.add_argument("--no-expect-insert-stop", action="store_true")
    parser.add_argument("--bases-before-insert", type=int)
    parser.add_argument("--selection-marker", default="")
    parser.add_argument("--plate-antibiotic", default="")
    parser.add_argument("--plate-antibiotic-concentration-ug-ml", type=float)
    parser.add_argument(
        "--selection-confirmation-basis",
        choices=["vector_map", "resolved_vector_record", "user_confirmed"],
        default="",
    )
    parser.add_argument("--selection-evidence-reference", default="")
    parser.add_argument("--arm-length", type=int, default=20)
    parser.add_argument("--primer-length", type=int, default=24)
    parser.add_argument("--output-decision", default="")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    output = Path(args.output).expanduser().resolve()
    decision_output = (
        Path(args.output_decision).expanduser().resolve()
        if args.output_decision
        else None
    )
    try:
        resolved_vector = Path(args.resolved_vector).expanduser().resolve()
        if args.junction_mode:
            if args.profile_id:
                raise ValueError(
                    "explicit_junction_cannot_use_versioned_profile_id"
                )
            if decision_output is None:
                raise ValueError("explicit_junction_output_decision_required")
            bool_pairs = (
                (
                    args.n_terminal_tag,
                    args.no_n_terminal_tag,
                    "explicit_junction_n_terminal_tag_choice_required",
                ),
                (
                    args.c_terminal_tag,
                    args.no_c_terminal_tag,
                    "explicit_junction_c_terminal_tag_choice_required",
                ),
                (
                    args.expect_insert_start,
                    args.no_expect_insert_start,
                    "explicit_junction_expect_insert_start_choice_required",
                ),
                (
                    args.expect_insert_stop,
                    args.no_expect_insert_stop,
                    "explicit_junction_expect_insert_stop_choice_required",
                ),
            )
            if any(not (positive or negative) for positive, negative, _ in bool_pairs):
                missing = next(
                    error
                    for positive, negative, error in bool_pairs
                    if not (positive or negative)
                )
                raise ValueError(missing)
            if args.bases_before_insert is None:
                raise ValueError("explicit_junction_bases_before_insert_required")
            if args.plate_antibiotic_concentration_ug_ml is None:
                raise ValueError("explicit_junction_plate_concentration_required")
            _, payload = propose_explicit(
                resolved_vector=resolved_vector,
                decision_output=decision_output,
                junction_mode=args.junction_mode,
                expression_host=args.expression_host,
                use_case=args.use_case,
                n_terminal_tag=bool(args.n_terminal_tag),
                c_terminal_tag=bool(args.c_terminal_tag),
                bases_before_insert=args.bases_before_insert,
                expect_insert_start=bool(args.expect_insert_start),
                expect_insert_stop=bool(args.expect_insert_stop),
                selection_marker=args.selection_marker,
                plate_antibiotic=args.plate_antibiotic,
                plate_antibiotic_concentration_ug_ml=(
                    args.plate_antibiotic_concentration_ug_ml
                ),
                selection_confirmation_basis=args.selection_confirmation_basis,
                selection_evidence_reference=args.selection_evidence_reference,
                site_5=args.site_5,
                site_3=args.site_3,
                site_5_position=args.site_5_position,
                site_3_position=args.site_3_position,
                junction_start=args.junction_start,
                junction_end=args.junction_end,
                arm_length_bp=args.arm_length,
                primer_length_bp=args.primer_length,
            )
        else:
            if decision_output is not None:
                raise ValueError(
                    "output_decision_requires_explicit_junction_mode"
                )
            payload = propose(
                resolved_vector=resolved_vector,
                profile_catalog=Path(args.profile_catalog).expanduser().resolve(),
                profile_id=str(args.profile_id or "").strip(),
            )
    except Exception as exc:
        payload = {
            "status": "error",
            "schema_version": SCHEMA_VERSION,
            "error": str(exc),
            "error_type": "junction_proposal_validation_failed",
        }
    _atomic_json(output, payload)
    artifact = {
        "role": "vector_junction_proposal",
        "schema_version": SCHEMA_VERSION,
        "path": str(output),
        "sha256": _sha256_file(output),
        "payload_sha256": _payload_sha256(payload),
    }
    output_artifacts = [artifact]
    if decision_output is not None and decision_output.is_file():
        decision_payload = _strict_json(decision_output)
        output_artifacts.insert(
            0,
            {
                "role": "vector_junction_decision",
                "schema_version": EXPLICIT_DECISION_SCHEMA_VERSION,
                "path": str(decision_output),
                "sha256": _sha256_file(decision_output),
                "payload_sha256": _semantic_payload_sha256(decision_payload),
            },
        )
    print(
        json.dumps(
            {
                "status": payload.get("status"),
                "summary": (
                    "Verified one exact vector junction proposal."
                    if payload.get("status") == "success"
                    else str(payload.get("reason") or payload.get("error") or "")
                ),
                "artifact": artifact,
                "output_artifacts": output_artifacts,
                # The runtime consumes stdout, not this script's private
                # in-memory payload. Preserve the Skill-owned input boundary.
                **({key: payload[key] for key in (
                    "resolution_state", "decision_owner", "missing_inputs",
                    "input_contract_required", "input_contract_id", "input_contract",
                ) if key in payload} if payload.get("status") == "requires_input" else {}),
            },
            ensure_ascii=False,
        )
    )
    if payload.get("status") == "error":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
