#!/usr/bin/env python3
"""Assess whether a PCR/assembly product needs T7 Endonuclease I error correction,
and emit a structured correction plan + wet-lab protocol step.

Oligo-pool-synthesised constructs accumulate mismatch errors that scale with
length / oligo count (expert rule: ~1000 bp from ~25 oligos -> ~40% error, needs
T7E1 mismatch-cleavage correction). This skill turns that domain rule into a
deterministic decision + a slow-anneal + T7E1 digest protocol.

Usage:
    python assess_error_correction.py --length 1200 [--oligo-count 28] \
        [--fragment-count 4] [--output-dir ./ec_out]
Output: compact JSON summary (<2KB) to stdout; correction_plan.json to --output-dir.
"""

import argparse
import hashlib
import json
import os
import re
import sys

# Thresholds (expert rule: >=1000 bp / ~25 oligos synthesis-error regime).
_LEN_RECOMMEND = 1000
_OLIGO_RECOMMEND = 20
_LEN_TWO_ROUNDS = 3000
_OLIGO_TWO_ROUNDS = 40


def _normalize_sequence(value: object) -> str:
    return "".join(str(value or "").split()).upper()


def _normalize_checksum(value: object) -> str:
    digest = str(value or "").strip().lower()
    if digest.startswith("sha256:"):
        digest = digest.split(":", 1)[1]
    return digest


def _sequence_checksum(sequence: str) -> str:
    return "sha256:" + hashlib.sha256(
        _normalize_sequence(sequence).encode("ascii")
    ).hexdigest()


def _reverse_complement(sequence: str) -> str:
    table = str.maketrans("ACGTRYKMSWBDHVN", "TGCAYRMKSWVHDBN")
    return _normalize_sequence(sequence).translate(table)[::-1]


def _oligo_direction(oligo: dict) -> str:
    explicit = str(oligo.get("direction") or "").strip().upper()
    if explicit in {"F", "FORWARD"}:
        return "F"
    if explicit in {"R", "REVERSE"}:
        return "R"
    name = str(oligo.get("name") or "").strip().upper()
    match = re.search(r"(?:^|[-_])(\d+)([FR])$", name)
    return match.group(2) if match else ""


def _oligo_set_checksum(oligos: list[dict]) -> str:
    canonical = "".join(
        "\t".join(
            [
                str(index),
                str(oligo.get("name") or ""),
                _oligo_direction(oligo),
                _normalize_sequence(oligo.get("sequence") or ""),
            ]
        )
        + "\n"
        for index, oligo in enumerate(oligos, start=1)
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _annealing_sequence(oligo: dict) -> str:
    """Return the v1 identity-bearing primer core, excluding verified 5' tails."""

    full = _normalize_sequence(oligo.get("sequence") or "")
    annealing = _normalize_sequence(oligo.get("annealing_sequence") or "")
    if not annealing:
        return full
    if not full.endswith(annealing):
        raise ValueError(
            f"primer_tail_binding_conflict:{oligo.get('name') or 'unnamed'}"
        )
    declared_tail = _normalize_sequence(oligo.get("five_prime_tail") or "")
    observed_tail = full[: len(full) - len(annealing)]
    if declared_tail and observed_tail != declared_tail:
        raise ValueError(
            f"primer_tail_sequence_conflict:{oligo.get('name') or 'unnamed'}"
        )
    return annealing


def _target_encoded_sequence(oligo: dict) -> str:
    """Return a v2 primer sequence after rejecting legacy tail semantics."""

    full = _normalize_sequence(oligo.get("sequence") or "")
    declared_tail = _normalize_sequence(oligo.get("five_prime_tail") or "")
    if declared_tail:
        raise ValueError(
            f"target_encoded_primer_has_five_prime_tail:"
            f"{oligo.get('name') or 'unnamed'}"
        )
    annealing = _normalize_sequence(oligo.get("annealing_sequence") or "")
    if annealing and annealing != full:
        raise ValueError(
            f"target_encoded_primer_annealing_sequence_conflict:"
            f"{oligo.get('name') or 'unnamed'}"
        )
    return full


def _largest_overlap(left: str, right: str, minimum: int = 8) -> int:
    for length in range(min(len(left), len(right)), minimum - 1, -1):
        if left[-length:] == right[:length]:
            return length
    return 0


def _reconstruct_target(
    oligos: list[dict],
    expected_length: int = 0,
    *,
    reconstruction_mode: str = "v1_core",
) -> dict:
    directions = [_oligo_direction(oligo) for oligo in oligos]
    if any(not direction for direction in directions):
        return {"status": "insufficient", "reason": "oligo_direction_missing", "sequence": ""}
    try:
        oriented = [
            (
                _target_encoded_sequence(oligo)
                if reconstruction_mode == "v2_target_encoded"
                else _annealing_sequence(oligo)
            )
            if direction == "F"
            else _reverse_complement(
                _target_encoded_sequence(oligo)
                if reconstruction_mode == "v2_target_encoded"
                else _annealing_sequence(oligo)
            )
            for oligo, direction in zip(oligos, directions, strict=True)
        ]
    except ValueError as exc:
        return {"status": "conflict", "reason": str(exc), "sequence": ""}
    has_coordinates = all(
        isinstance(oligo.get("target_start"), int)
        and isinstance(oligo.get("target_end"), int)
        for oligo in oligos
    )
    if has_coordinates:
        canvas_length = expected_length or max(int(o["target_end"]) for o in oligos)
        canvas: list[str | None] = [None] * canvas_length
        for oligo, segment in zip(oligos, oriented, strict=True):
            start = int(oligo["target_start"])
            end = int(oligo["target_end"])
            if start < 0 or end > canvas_length or end - start != len(segment):
                return {"status": "conflict", "reason": "oligo_coordinate_length_conflict", "sequence": ""}
            for offset, base in enumerate(segment, start=start):
                if canvas[offset] not in (None, base):
                    return {"status": "conflict", "reason": f"oligo_base_conflict_at_{offset}", "sequence": ""}
                canvas[offset] = base
        if any(base is None for base in canvas):
            return {"status": "conflict", "reason": "oligo_coverage_gap", "sequence": ""}
        sequence = "".join(str(base) for base in canvas)
    else:
        sequence = oriented[0]
        for segment in oriented[1:]:
            overlap = _largest_overlap(sequence, segment)
            if not overlap:
                return {"status": "conflict", "reason": "adjacent_oriented_oligos_do_not_overlap", "sequence": ""}
            sequence += segment[overlap:]
    if expected_length and len(sequence) != expected_length:
        return {
            "status": "conflict",
            "reason": f"reconstructed_length_{len(sequence)}_does_not_match_expected_{expected_length}",
            "sequence": sequence,
        }
    return {"status": "verified", "reason": "ordered_oligos_reconstruct_target", "sequence": sequence}


def _positive_int(value: object, *, error: str, allow_zero: bool = False) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(error) from None
    if parsed < 0 or (parsed == 0 and not allow_zero):
        raise ValueError(error)
    return parsed


def _bind_sequence_scopes(
    design: dict,
    *,
    reconstructed_sequence: str,
    design_length: int,
    design_sequence_hash: str,
) -> dict:
    """Bind biological core and physical target without inferring v2 by shape."""

    schema = str(design.get("schema_version") or "").strip()
    physical_hash = _sequence_checksum(reconstructed_sequence)
    if schema != "primerize_pca.v2":
        return {
            "primer_schema_version": schema or None,
            "sequence_scope": "core_insert",
            "core_insert": {
                "length_bp": design_length,
                "sequence_sha256": design_sequence_hash or physical_hash,
                "target_start_0_based": 0,
                "target_end_0_based": design_length,
            },
            "assembly_target": {
                "scope": "core_insert",
                "encoding_mode": "identity_target",
                "length_bp": design_length,
                "sequence_sha256": design_sequence_hash or physical_hash,
            },
        }

    if str(design.get("assembly_mode") or "").strip() != "vector_cloning":
        raise ValueError("primerize_pca_v2_assembly_mode_invalid")
    assembly_target = design.get("assembly_target")
    core_insert = design.get("core_insert")
    if not isinstance(assembly_target, dict) or not isinstance(core_insert, dict):
        raise ValueError("primerize_pca_v2_sequence_scopes_missing")
    if (
        assembly_target.get("scope") != "expected_post_pcr_insert"
        or assembly_target.get("encoding_mode") != "target_encoded_homology"
    ):
        raise ValueError("primerize_pca_v2_assembly_target_mode_invalid")
    assembly_length = _positive_int(
        assembly_target.get("length_bp"),
        error="primerize_pca_v2_assembly_target_length_invalid",
    )
    assembly_hash = str(assembly_target.get("sequence_sha256") or "")
    if (
        assembly_length != design_length
        or _normalize_checksum(assembly_hash)
        != _normalize_checksum(design_sequence_hash)
        or assembly_length != len(reconstructed_sequence)
        or _normalize_checksum(assembly_hash) != _normalize_checksum(physical_hash)
    ):
        raise ValueError("primerize_pca_v2_assembly_target_binding_conflict")

    core_length = _positive_int(
        core_insert.get("length_bp"),
        error="primerize_pca_v2_core_insert_length_invalid",
    )
    core_start = _positive_int(
        core_insert.get("target_start_0_based"),
        error="primerize_pca_v2_core_interval_invalid",
        allow_zero=True,
    )
    core_end = _positive_int(
        core_insert.get("target_end_0_based"),
        error="primerize_pca_v2_core_interval_invalid",
    )
    core_hash = str(core_insert.get("sequence_sha256") or "")
    if (
        core_start >= core_end
        or core_end > assembly_length
        or core_end - core_start != core_length
    ):
        raise ValueError("primerize_pca_v2_core_interval_conflict")
    observed_core = reconstructed_sequence[core_start:core_end]
    if _normalize_checksum(core_hash) != _normalize_checksum(
        _sequence_checksum(observed_core)
    ):
        raise ValueError("primerize_pca_v2_core_insert_sha256_conflict")

    composition = assembly_target.get("composition")
    composition = composition if isinstance(composition, dict) else {}
    left = reconstructed_sequence[:core_start]
    right = reconstructed_sequence[core_end:]
    if composition.get("order") != [
        "left_homology_arm",
        "core_insert",
        "right_homology_arm",
    ]:
        raise ValueError("primerize_pca_v2_composition_order_invalid")
    for field, sequence in (
        ("left_homology_arm_sha256", left),
        ("core_insert_sha256", observed_core),
        ("right_homology_arm_sha256", right),
    ):
        if _normalize_checksum(composition.get(field)) != _normalize_checksum(
            _sequence_checksum(sequence)
        ):
            raise ValueError(f"primerize_pca_v2_composition_{field}_conflict")

    return {
        "primer_schema_version": schema,
        "sequence_scope": "physical_assembly_target",
        "core_insert": {
            "scope": str(
                core_insert.get("scope") or "approved_optimized_core_insert"
            ),
            "length_bp": core_length,
            "sequence_sha256": core_hash,
            "target_start_0_based": core_start,
            "target_end_0_based": core_end,
        },
        "assembly_target": {
            "scope": "expected_post_pcr_insert",
            "encoding_mode": "target_encoded_homology",
            "length_bp": assembly_length,
            "sequence_sha256": assembly_hash,
            "composition": composition,
        },
    }


def _load_primer_design(path: str) -> dict:
    if not path:
        return {}
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("primer design must be a JSON object")
    return data


def _file_checksum(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _bind_inputs(args: argparse.Namespace) -> dict:
    design = _load_primer_design(args.primer_design)
    design_schema = str(design.get("schema_version") or "").strip()
    if design_schema.startswith("primerize_pca.") and design_schema not in {
        "primerize_pca.v1",
        "primerize_pca.v2",
    }:
        raise ValueError(f"unsupported_primerize_schema:{design_schema}")
    reconstruction_mode = (
        "v2_target_encoded"
        if design_schema == "primerize_pca.v2"
        else "v1_core"
    )
    primers = design.get("primers") or design.get("oligos") or []
    primers = primers if isinstance(primers, list) else []
    design_length = design.get("gene_length")
    try:
        design_length = int(design_length) if design_length not in (None, "") else 0
    except (TypeError, ValueError):
        raise ValueError(f"invalid_primer_design_gene_length:{design_length}") from None
    declared_design_count = design.get("primer_count") or design.get("oligo_count")
    try:
        design_count = (
            int(declared_design_count)
            if declared_design_count not in (None, "")
            else len(primers)
        )
    except (TypeError, ValueError):
        raise ValueError(
            f"invalid_primer_design_oligo_count:{declared_design_count}"
        ) from None
    if primers and declared_design_count not in (None, "") and design_count != len(primers):
        raise ValueError(
            f"oligo_count_conflict:primer_design_{design_count}:observed_{len(primers)}"
        )

    if args.length and design_length and args.length != design_length:
        raise ValueError(
            f"length_conflict:cli_{args.length}:primer_design_{design_length}"
        )
    if args.oligo_count and design_count and args.oligo_count != design_count:
        raise ValueError(
            f"oligo_count_conflict:cli_{args.oligo_count}:primer_design_{design_count}"
        )

    declared_primer_hash = (
        args.primer_set_sha256 or design.get("primer_set_sha256") or ""
    )
    observed_primer_hash = _oligo_set_checksum(primers) if primers else ""
    if (
        declared_primer_hash
        and observed_primer_hash
        and _normalize_checksum(declared_primer_hash)
        != _normalize_checksum(observed_primer_hash)
    ):
        raise ValueError(
            "primer_set_sha256_conflict:"
            f"expected_{_normalize_checksum(declared_primer_hash)}:"
            f"observed_{_normalize_checksum(observed_primer_hash)}"
        )

    design_sequence_hash = (
        design.get("sequence_checksum") or design.get("input_sequence_sha256") or ""
    )
    reconstruction = (
        _reconstruct_target(
            primers,
            expected_length=design_length,
            reconstruction_mode=reconstruction_mode,
        )
        if primers
        else {"status": "insufficient", "reason": "primer_set_missing", "sequence": ""}
    )
    if reconstruction["status"] == "conflict":
        raise ValueError(
            f"primer_target_reconstruction_conflict:{reconstruction['reason']}"
        )
    if design_sequence_hash and reconstruction["status"] == "verified":
        reconstructed_hash = _sequence_checksum(reconstruction["sequence"])
        if _normalize_checksum(design_sequence_hash) != _normalize_checksum(reconstructed_hash):
            raise ValueError(
                "primer_target_sha256_conflict:"
                f"expected_{_normalize_checksum(design_sequence_hash)}:"
                f"observed_{_normalize_checksum(reconstructed_hash)}"
            )
    if (
        args.sequence_sha256
        and design_sequence_hash
        and _normalize_checksum(args.sequence_sha256)
        != _normalize_checksum(design_sequence_hash)
    ):
        raise ValueError(
            "sequence_sha256_conflict:"
            f"expected_{_normalize_checksum(args.sequence_sha256)}:"
            f"primer_design_{_normalize_checksum(design_sequence_hash)}"
        )
    sequence_hash = args.sequence_sha256 or design_sequence_hash
    length = args.length or design_length
    oligo_count = args.oligo_count or design_count
    if length <= 0:
        raise ValueError("assembled construct length is required and must be positive")

    if design:
        sequence_scopes = _bind_sequence_scopes(
            design,
            reconstructed_sequence=str(reconstruction.get("sequence") or ""),
            design_length=design_length,
            design_sequence_hash=str(design_sequence_hash or ""),
        )
    else:
        sequence_scopes = {
            "primer_schema_version": None,
            "sequence_scope": "legacy_assembled_construct",
            "core_insert": None,
            "assembly_target": {
                "scope": "legacy_assembled_construct",
                "encoding_mode": "unresolved",
                "length_bp": length,
                "sequence_sha256": sequence_hash or None,
            },
        }

    verified = bool(
        design
        and sequence_hash
        and declared_primer_hash
        and observed_primer_hash
        and reconstruction["status"] == "verified"
    )
    warnings: list[str] = []
    if not sequence_hash:
        warnings.append("target sequence hash is missing")
    if not declared_primer_hash:
        warnings.append("primer-set hash inferred or unavailable")
    if reconstruction["status"] != "verified":
        warnings.append("target reconstruction is unavailable for legacy primer design")
    return {
        "length_bp": length,
        "oligo_count": oligo_count,
        "sequence_sha256": sequence_hash or None,
        "primer_set_sha256": observed_primer_hash or declared_primer_hash or None,
        "binding_status": "verified" if verified else "inferred",
        "source_primer_design": args.primer_design or None,
        "target_reconstruction_status": reconstruction["status"],
        "primer_schema_version": sequence_scopes["primer_schema_version"],
        "sequence_scope": sequence_scopes["sequence_scope"],
        "core_insert": sequence_scopes["core_insert"],
        "assembly_target": sequence_scopes["assembly_target"],
        "primer_sequence_scope": (
            "full_order_sequences_for_primer_set_hash_and_target_reconstruction"
            if reconstruction_mode == "v2_target_encoded"
            else "full_order_sequences_for_primer_set_hash;annealing_sequences_for_target_reconstruction"
        ),
        "warnings": warnings,
    }


def _t7_protocol() -> dict:
    """Return the only reviewed, productized T7E1 correction protocol."""
    return {
        "protocol_schema": "t7e1_correction_protocol.v1",
        "rounds": 1,
        "repeat_cycle_status": "not_required",
        "target_dna_ng": 600.0,
        "pca_product_concentration_measurement": "Qubit_or_equivalent_fluorometer",
        "pca_product_volume_formula": "min(600 / C_PCA, 23)",
        "max_pca_product_ul": 23.0,
        "insufficient_mass_policy": (
            "use_all_available_up_to_23_ul_and_record_actual_mass"
        ),
        "slow_anneal_reaction_ul": 45.0,
        "slow_anneal_buffer_name": "T7 10x Reaction Buffer",
        "slow_anneal_buffer_ul": 4.5,
        "slow_anneal_initial_temperature_c": 95.0,
        "slow_anneal_initial_seconds": 300,
        "slow_anneal_cool_temperature_c": 4.0,
        "slow_anneal_cool_seconds": 300,
        "slow_anneal_reanneal_temperature_c": 37.0,
        "slow_anneal_reanneal_seconds": 300,
        "slow_anneal_hold_temperature_c": 4.0,
        "digest_reaction_ul": 25.0,
        "digest_buffer_name": "T7 10x Reaction Buffer",
        "digest_buffer_ul": 1.0,
        "digest_water_ul": 8.0,
        "digest_slow_anneal_product_ul": 15.0,
        "enzyme_name": "T7 Endonuclease I",
        "enzyme_concentration_u_per_ul": 10.0,
        "enzyme_ul": 1.0,
        "enzyme_addition_order": "last",
        "digest_temperature_c": 37.0,
        "digest_seconds": 1200,
        "inactivation_temperature_c": 85.0,
        "inactivation_seconds": 900,
        "digest_hold_temperature_c": 4.0,
        "post_pcr_template_source": "error_corrected_product",
    }


def main():
    p = argparse.ArgumentParser(description="Assess T7E1 error-correction need for an assembly product")
    p.add_argument("--length", type=int, default=0, help="assembled construct length (bp)")
    p.add_argument("--oligo-count", type=int, default=0, help="number of oligos synthesised for the construct")
    p.add_argument("--fragment-count", type=int, default=0, help="number of assembly fragments")
    p.add_argument("--output-dir", default="./ec_out")
    p.add_argument("--force-rounds", type=int, default=0, help="override recommended correction rounds")
    p.add_argument("--primer-design", default="", help="Primerize design JSON to bind length/count/hashes")
    p.add_argument("--sequence-sha256", default="", help="expected target sequence sha256")
    p.add_argument("--primer-set-sha256", default="", help="expected ordered primer-set sha256")
    args = p.parse_args()

    if args.force_rounds < 0:
        print(json.dumps({
            "status": "error",
            "error_type": "error_correction_input_conflict",
            "error": "force_rounds must be zero (auto) or a positive override",
        }, ensure_ascii=False))
        sys.exit(1)
    if args.force_rounds > 1:
        print(json.dumps({
            "status": "error",
            "error_type": "error_correction_rounds_not_supported",
            "error": (
                "An explicit request for more than one T7E1 correction round "
                "cannot be executed by the controlled protocol. Only one reviewed "
                "round is productized; a multi-round request requires an approved "
                "intermediate cleanup, re-amplification, and input-provenance contract. "
                "The request was not silently capped."
            ),
            "requested_rounds": args.force_rounds,
            "productized_round_limit": 1,
        }, ensure_ascii=False))
        sys.exit(1)

    try:
        binding = _bind_inputs(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({
            "status": "error",
            "error_type": "error_correction_input_conflict",
            "error": str(exc),
        }, ensure_ascii=False))
        sys.exit(1)

    length = binding["length_bp"]
    oligos = binding["oligo_count"]

    threshold_recommended = length >= _LEN_RECOMMEND or oligos >= _OLIGO_RECOMMEND
    forced_override = args.force_rounds > 0
    recommended = threshold_recommended or forced_override
    if not recommended:
        assessed_rounds = 0
    elif args.force_rounds > 0:
        assessed_rounds = args.force_rounds
    elif length >= _LEN_TWO_ROUNDS or oligos >= _OLIGO_TWO_ROUNDS:
        assessed_rounds = 2
    else:
        assessed_rounds = 1
    executable_rounds = min(assessed_rounds, 1)
    additional_rounds_not_executed = assessed_rounds - executable_rounds
    execution_cap_applied = additional_rounds_not_executed > 0
    round_assessment = {
        "assessed_rounds": assessed_rounds,
        "executable_rounds": executable_rounds,
        "productized_round_limit": 1,
        "execution_cap_applied": execution_cap_applied,
        "additional_rounds_not_executed": additional_rounds_not_executed,
        "residual_risk_review_required": execution_cap_applied,
        "disposition": (
            "additional_rounds_not_executed_requires_expert_review"
            if execution_cap_applied
            else "none"
        ),
    }

    reasons = []
    if length >= _LEN_RECOMMEND:
        reasons.append(f"construct {length} bp ≥ {_LEN_RECOMMEND} bp synthesis-error threshold")
    if oligos >= _OLIGO_RECOMMEND:
        reasons.append(f"{oligos} oligos ≥ {_OLIGO_RECOMMEND} (cumulative mismatch risk)")
    if forced_override:
        reasons.append(
            f"explicit force-rounds override requested {args.force_rounds} round(s)"
        )
    if not threshold_recommended and not forced_override:
        reasons.append(f"construct {length} bp / {oligos} oligos below correction thresholds")

    decision_provenance = {
        "basis": "forced_override" if forced_override else "threshold_rule",
        "threshold_recommended": threshold_recommended,
        "force_rounds": args.force_rounds if forced_override else None,
        "assessed_rounds": assessed_rounds,
        "productized_round_limit": 1,
        "execution_cap_applied": execution_cap_applied,
    }

    os.makedirs(args.output_dir, exist_ok=True)
    plan = {
        "schema_version": "error_correction_plan.v1",
        "decision": "recommended" if recommended else "not_required",
        "recommended": recommended,
        # `rounds` is the executable, protocol-bound count.  The independently
        # assessed count and any unexecuted rounds remain explicit below.
        "rounds": executable_rounds,
        "round_assessment": round_assessment,
        "reason": "; ".join(reasons),
        "inputs": {
            "length_bp": length,
            "oligo_count": oligos,
            "fragment_count": args.fragment_count,
            "sequence_sha256": binding["sequence_sha256"],
            "sequence_scope": binding["sequence_scope"],
            "core_insert": binding["core_insert"],
            "assembly_target": binding["assembly_target"],
            "primer_set_sha256": binding["primer_set_sha256"],
            "binding_status": binding["binding_status"],
            "source_primer_design": binding["source_primer_design"],
        },
        "input_binding": binding,
        "decision_provenance": decision_provenance,
        "protocol": _t7_protocol() if recommended else None,
        "downstream_action": (
            "protocol_review_must_accept_residual_fidelity_risk"
            if execution_cap_applied
            else (
                "continue_with_assessed_correction_branch"
                if recommended
                else "omit_error_correction"
            )
        ),
        "audit_note": (
            "Error correction is a wet-lab mismatch-cleavage step; record rounds and "
            "stop-points in the SOP. The controlled route executes no more than one "
            "reviewed round; any additional risk-indicated round remains unexecuted "
            "and requires explicit residual-risk review."
        ),
    }
    plan_path = os.path.join(args.output_dir, "correction_plan.json")
    with open(plan_path, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
    plan_artifact = {
        "role": "error_correction_plan",
        "path": plan_path,
        "sha256": _file_checksum(plan_path),
        "schema_version": "error_correction_plan.v1",
    }

    summary = {
        "status": "success",
        "summary": (
            f"T7E1 error correction {'RECOMMENDED' if recommended else 'not required'} "
            f"for {length} bp / {oligos} oligos"
            + (
                f" — assessed {assessed_rounds} round(s), controlled protocol "
                f"executes {executable_rounds} reviewed round(s)"
                if recommended
                else ""
            )
            + (
                f"; {additional_rounds_not_executed} additional round(s) are not "
                "executed and require residual-risk review"
                if execution_cap_applied
                else ""
            )
        ),
        "recommended": recommended,
        "decision": plan["decision"],
        "rounds": executable_rounds,
        "assessed_rounds": assessed_rounds,
        "round_assessment": round_assessment,
        "reason": plan["reason"],
        "input_binding": binding,
        "decision_provenance": decision_provenance,
        "downstream_action": plan["downstream_action"],
        "warnings": (
            [
                "The risk rule indicated more correction rounds than the controlled "
                "protocol can execute. The additional round is not included and must "
                "be addressed in protocol review."
            ]
            if execution_cap_applied
            else []
        ),
        "output_files": {"correction_plan_json": plan_path},
        "output_artifacts": [plan_artifact],
        "artifact": plan_artifact,
        "error": None,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
