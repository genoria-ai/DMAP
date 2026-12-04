#!/usr/bin/env python3
"""Fill PCA protocol parameters from design_handoff.json.

Reads design_handoff.json from workspace, computes all pre-calculable
parameters for PCA assembly, marks dynamic parameters with formulas,
and writes filled_protocol.md ready for SOP generation.

Usage:
    python fill_protocol.py --workspace /home/user/bucket

Output: JSON summary to stdout, writes filled_protocol.md to workspace.
"""

import argparse
import json
import math
import os
import sys
from datetime import datetime, timezone


# ---------------------------------------------------------------------------
# Parameter computation
# ---------------------------------------------------------------------------

def compute_params(handoff: dict, parameter_manifest: dict | None = None) -> dict:
    gene_info = handoff.get("gene_info", {})
    assembly_design = handoff.get("assembly_design", {})
    primers_data = handoff.get("primers", {})
    vector_info = handoff.get("vector", {})
    correction_info = handoff.get("error_correction", {})
    manifest_parameters: dict = {}
    core_insert_length_bp = 0
    core_insert_checksum = ""
    target_scope = "core_insert"
    primerize_schema_version = "primerize_pca.v1"

    if parameter_manifest is not None:
        if (
            parameter_manifest.get("schema_version")
            != "protocol_parameter_manifest.v1"
            or parameter_manifest.get("workflow_type") != "PCA_ASSEMBLY_V1"
            or parameter_manifest.get("status") != "ready"
            or parameter_manifest.get("unresolved")
        ):
            raise ValueError("protocol_parameter_manifest.json is not ready")
        identity = parameter_manifest.get("identity") or {}
        design = parameter_manifest.get("design") or {}
        manifest_vector = parameter_manifest.get("vector") or {}
        manifest_correction = parameter_manifest.get("error_correction") or {}
        flanking = design.get("flanking_primers") or {}
        core_insert_length_bp = int(identity.get("sequence_length_bp") or 0)
        core_insert_checksum = str(identity.get("sequence_checksum") or "")
        target_scope = str(design.get("target_scope") or "core_insert")
        primerize_schema_version = str(
            design.get("primerize_schema_version") or "primerize_pca.v1"
        )
        gene_info = {
            "gene_id": identity.get("gene_id"),
            "gene_length_bp": design.get("assembly_target_length_bp")
            or identity.get("sequence_length_bp"),
        }
        assembly_design = {"oligo_count": design.get("primer_count")}
        primers_data = {
            "forward_Tm": flanking.get("forward_tm_c"),
            "reverse_Tm": flanking.get("reverse_tm_c"),
        }
        vector_info = manifest_vector
        correction_info = manifest_correction
        manifest_parameters = parameter_manifest.get("protocol_parameters") or {}

    gene_name = str(gene_info.get("gene_id") or "").strip()
    gene_length_bp = int(gene_info.get("gene_length_bp") or 0)
    oligo_count = int(assembly_design.get("oligo_count") or 0)
    if not gene_name or gene_length_bp <= 0 or oligo_count <= 0:
        raise ValueError(
            "gene_id, positive gene_length_bp, and positive assembly_design.oligo_count are required"
        )

    # --- Static / pre-computable ---

    if parameter_manifest is None:
        raise ValueError("protocol_parameter_manifest.json is required")
    pool_parameters = manifest_parameters.get("oligo_pool") or {}
    pca_parameters = manifest_parameters.get("pca") or {}
    bead_parameters = manifest_parameters.get("bead_cleanup") or {}
    post_parameters = manifest_parameters.get("post_pcr") or {}
    colony_parameters = manifest_parameters.get("colony_pcr") or {}
    gibson_parameters = manifest_parameters.get("gibson") or {}
    transformation_parameters = manifest_parameters.get("transformation") or {}
    selection_parameters = manifest_parameters.get("selection") or {}
    try:
        oligo_pool_vol_uL = float(pool_parameters["total_volume_ul"])
        pca_reaction_volume_uL = float(pca_parameters["reaction_volume_ul"])
        pca_master_mix_uL = float(pca_parameters["master_mix_ul"])
        pca_pool_input_uL = float(pca_parameters["oligo_pool_input_ul"])
        pca_water_uL = float(pca_parameters["water_ul"])
        pca_cycles = int(pca_parameters["cycles"])
        pca_annealing_c = float(pca_parameters["annealing_temperature_c"])
        extension_sec = int(pca_parameters["extension_seconds"])
        post_reaction_volume_uL = float(post_parameters["reaction_volume_ul"])
        post_master_mix_uL = float(post_parameters["master_mix_ul"])
        post_forward_uL = float(post_parameters["forward_primer_ul"])
        post_reverse_uL = float(post_parameters["reverse_primer_ul"])
        post_template_uL = float(post_parameters["template_ul"])
        post_water_uL = float(post_parameters["water_ul"])
        phase3_beads = float(bead_parameters["pca_bead_volume_ul"])
        phase8_beads = float(bead_parameters["post_pcr_bead_volume_ul"])
        colony_cycles = int(colony_parameters["cycles"])
        colony_annealing_c = float(colony_parameters["annealing_temperature_c"])
        colony_ext_sec = int(colony_parameters["extension_seconds"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"protocol parameter manifest is incomplete: {exc}") from exc
    if min(
        oligo_pool_vol_uL,
        pca_reaction_volume_uL,
        pca_cycles,
        pca_annealing_c,
        extension_sec,
        post_reaction_volume_uL,
        phase3_beads,
        phase8_beads,
        colony_cycles,
        colony_annealing_c,
        colony_ext_sec,
    ) <= 0:
        raise ValueError("protocol parameter manifest contains non-positive PCA values")
    expected_p510 = {
        "master_mix_vendor": "Vazyme",
        "master_mix_name": "2 × Phanta Flash Master Mix",
        "master_mix_catalog": "P510",
        "master_mix_variant": "non-dye",
    }
    for group_name, values in (("pca", pca_parameters), ("post_pcr", post_parameters)):
        for field, expected in expected_p510.items():
            if values.get(field) != expected:
                raise ValueError(f"{group_name}.{field} must bind Vazyme P510 non-dye")
    expected_beads = {
        "bead_vendor": "MGI Tech",
        "bead_product_name": "MGIEasy DNA Clean Beads",
        "bead_catalog": "1000005278",
        "bead_specification": "8 mL",
    }
    for field, expected in expected_beads.items():
        if bead_parameters.get(field) != expected:
            raise ValueError(f"bead_cleanup.{field} must bind MGI 1000005278")
    expected_p222 = {
        "master_mix_vendor": "Vazyme",
        "master_mix_name": "2 × Rapid Taq Master Mix",
        "master_mix_catalog": "P222",
        "master_mix_variant": "green_loading_buffer",
    }
    for field, expected in expected_p222.items():
        if colony_parameters.get(field) != expected:
            raise ValueError(f"colony_pcr.{field} must bind Vazyme P222")
    expected_colony_gate = {
        "screen_count_status": "requires_user_confirmation_after_plating",
        "screen_count_confirmation_step_id": "S11-0",
        "screen_count_manual_only": True,
        "positive_control_required": True,
        "negative_control_required": True,
        "reaction_count_formula": "N_colonies + positive_control + negative_control",
        "master_mix_dead_volume_status": "requires_user_confirmation",
    }
    for field, expected in expected_colony_gate.items():
        if colony_parameters.get(field) != expected:
            raise ValueError(f"colony_pcr.{field} must preserve manual screening gate")
    source_concentration = float(pool_parameters.get("source_concentration_um") or 0)
    working_concentration = float(pool_parameters.get("working_concentration_um") or 0)
    working_volume = float(
        pool_parameters.get("working_solution_volume_per_oligo_ul") or 0
    )
    stock_input = float(pool_parameters.get("stock_input_per_oligo_ul") or 0)
    working_water = float(
        pool_parameters.get("working_dilution_water_per_oligo_ul") or 0
    )
    pool_aliquot = float(pool_parameters.get("aliquot_per_oligo_ul") or 0)
    expected_pool = pool_aliquot * oligo_count
    if not math.isclose(oligo_pool_vol_uL, expected_pool, abs_tol=0.001):
        raise ValueError("oligo pool total does not match primer count and aliquot")
    if (
        min(source_concentration, working_concentration, working_volume) <= 0
        or not math.isclose(
            stock_input * source_concentration,
            working_volume * working_concentration,
            abs_tol=0.001,
        )
        or not math.isclose(stock_input + working_water, working_volume, abs_tol=0.001)
        or not math.isclose(
            float(pool_parameters.get("stock_input_total_ul") or 0),
            stock_input * oligo_count,
            abs_tol=0.001,
        )
        or not math.isclose(
            float(pool_parameters.get("working_dilution_water_total_ul") or 0),
            working_water * oligo_count,
            abs_tol=0.001,
        )
        or oligo_pool_vol_uL
        > float(pool_parameters.get("pool_container_working_capacity_ul") or 0)
    ):
        raise ValueError("oligo working-solution/pool mass balance is inconsistent")
    colony_annealing_temp = f"{colony_annealing_c:g}°C"
    colony_annealing_note = "From hash-bound protocol_parameter_manifest.json"

    # Vector identity changes ClonExpress II input mass and must never be guessed.
    vector_name = str(vector_info.get("name") or "").strip()
    vector_length_bp = int(vector_info.get("length_bp") or 0)
    linearization = manifest_vector.get("linearization") or {}
    linearized_vector_length_bp = int(
        linearization.get("linearized_length_bp") or 0
    )
    if not vector_name or vector_length_bp <= 0:
        raise ValueError("explicit vector.name and positive vector.length_bp are required")
    if (
        linearized_vector_length_bp <= 0
        or not manifest_vector.get("homology_junction_artifact")
        or not manifest_vector.get("sequence_sha256")
        or not manifest_vector.get("linearized_sequence_sha256")
        or (manifest_vector.get("linearization") or {}).get("confirmation_step_id")
        != "S0-VECTOR"
        or (manifest_vector.get("linearization") or {}).get(
            "ready_confirmation_required"
        )
        is not True
        or not (manifest_vector.get("homology_arms") or {}).get("left")
        or not (manifest_vector.get("homology_arms") or {}).get("right")
    ):
        raise ValueError("hash-bound vector linearization/homology evidence is required")
    for field in (
        "marker_gene",
        "antibiotic",
        "working_plate_concentration_ug_ml",
        "confirmation_status",
        "confirmation_basis",
    ):
        if selection_parameters.get(field) != (
            manifest_vector.get("selection") or {}
        ).get(field):
            raise ValueError(f"vector selection binding mismatch: {field}")

    correction_recommended = correction_info.get("recommended")
    correction_rounds = correction_info.get("rounds")
    if not isinstance(correction_recommended, bool) or not isinstance(
        correction_rounds, int
    ):
        raise ValueError("explicit error_correction.recommended/rounds are required")
    if not correction_recommended and correction_rounds != 0:
        raise ValueError("error_correction rounds must be 0 when not recommended")
    round_assessment = correction_info.get("round_assessment") or {}
    assessed_rounds = round_assessment.get("assessed_rounds")
    executable_rounds = round_assessment.get("executable_rounds")
    additional_rounds = round_assessment.get("additional_rounds_not_executed")
    cap_applied = round_assessment.get("execution_cap_applied")
    residual_review_required = round_assessment.get(
        "residual_risk_review_required"
    )
    if (
        isinstance(assessed_rounds, bool)
        or not isinstance(assessed_rounds, int)
        or isinstance(executable_rounds, bool)
        or not isinstance(executable_rounds, int)
        or isinstance(additional_rounds, bool)
        or not isinstance(additional_rounds, int)
        or round_assessment.get("productized_round_limit") != 1
        or executable_rounds != correction_rounds
        or additional_rounds != assessed_rounds - executable_rounds
        or cap_applied != (additional_rounds > 0)
        or residual_review_required is not cap_applied
        or round_assessment.get("disposition")
        != (
            "additional_rounds_not_executed_requires_expert_review"
            if cap_applied
            else "none"
        )
    ):
        raise ValueError("error_correction round assessment is invalid")
    correction_parameters = manifest_parameters.get("error_correction") or {}
    if correction_recommended:
        if correction_rounds != 1:
            raise ValueError("only one reviewed T7E1 correction round is supported")
        expected_correction = {
            "protocol_schema": "t7e1_correction_protocol.v1",
            "rounds": 1,
            "repeat_cycle_status": "not_required",
            "pca_product_concentration_measurement": "Qubit_or_equivalent_fluorometer",
            "pca_product_volume_formula": "min(600 / C_PCA, 23)",
            "insufficient_mass_policy": "use_all_available_up_to_23_ul_and_record_actual_mass",
            "slow_anneal_buffer_name": "T7 10x Reaction Buffer",
            "digest_buffer_name": "T7 10x Reaction Buffer",
            "enzyme_name": "T7 Endonuclease I",
            "enzyme_addition_order": "last",
            "post_pcr_template_source": "error_corrected_product",
        }
        for field, expected in expected_correction.items():
            if correction_parameters.get(field) != expected:
                raise ValueError(
                    f"error_correction.{field} differs from the reviewed one-round protocol"
                )
    elif correction_parameters:
        raise ValueError(
            "error_correction parameters must be absent when correction is not recommended"
        )

    # --- Reaction systems ---

    # Phase 2/3 values are already derived and provenance-bound in the manifest.
    pca_ddH2O = pca_water_uL

    # Phase 5: Slow annealing system (45 μL)
    # Input: PCA product (600 ng, X μL — dynamic) + T7 Buffer 4.5 μL + water to 45 μL
    sa_t7_buffer_uL = float(
        correction_parameters.get("slow_anneal_buffer_ul") or 0
    )
    sa_total_uL = float(
        correction_parameters.get("slow_anneal_reaction_ul") or 0
    )
    correction_target_ng = float(
        correction_parameters.get("target_dna_ng") or 0
    )
    correction_max_product_ul = float(
        correction_parameters.get("max_pca_product_ul") or 0
    )
    sa_formula = (
        f"X = {correction_target_ng:g} ÷ C_PCA　　"
        "(C_PCA = Qubit-measured concentration of the purified PCA product, in ng/μL)\n"
        f"   ▶ If X ≤ {correction_max_product_ul:g} μL: use X μL\n"
        f"   ▶ If X > {correction_max_product_ul:g} μL (less than {correction_target_ng:g} ng is available): use all {correction_max_product_ul:g} μL and record the actual amount\n"
        f"   ▶ ddH2O volume = {sa_total_uL} - {sa_t7_buffer_uL} - X μL"
    )
    if correction_recommended:
        correction_numeric_fields = (
            "target_dna_ng",
            "max_pca_product_ul",
            "slow_anneal_reaction_ul",
            "slow_anneal_buffer_ul",
            "slow_anneal_initial_temperature_c",
            "slow_anneal_initial_seconds",
            "slow_anneal_cool_temperature_c",
            "slow_anneal_cool_seconds",
            "slow_anneal_reanneal_temperature_c",
            "slow_anneal_reanneal_seconds",
            "slow_anneal_hold_temperature_c",
            "digest_reaction_ul",
            "digest_buffer_ul",
            "digest_water_ul",
            "digest_slow_anneal_product_ul",
            "enzyme_concentration_u_per_ul",
            "enzyme_ul",
            "digest_temperature_c",
            "digest_seconds",
            "inactivation_temperature_c",
            "inactivation_seconds",
            "digest_hold_temperature_c",
        )
        for field in correction_numeric_fields:
            value = correction_parameters.get(field)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or float(value) <= 0
            ):
                raise ValueError(
                    f"error_correction.{field} must be a positive reviewed value"
                )
        digest_component_total = sum(
            float(correction_parameters[field])
            for field in (
                "digest_buffer_ul",
                "digest_water_ul",
                "digest_slow_anneal_product_ul",
                "enzyme_ul",
            )
        )
        if not math.isclose(
            digest_component_total,
            float(correction_parameters["digest_reaction_ul"]),
            abs_tol=0.001,
        ):
            raise ValueError(
                "error-correction digest components do not sum to the reaction volume"
            )

    post_pcr_ddH2O = post_water_uL

    # Phase 9: Vazyme ClonExpress II C112 assembly (20 μL)
    expected_kit_binding = {
        "assembly_method": "clonexpress_ii",
        "kit_vendor": "Vazyme",
        "kit_name": "ClonExpress II One Step Cloning Kit",
        "kit_catalog": "C112",
    }
    for field, expected in expected_kit_binding.items():
        if gibson_parameters.get(field) != expected:
            raise ValueError(
                f"manifest assembly product binding mismatch: {field}={gibson_parameters.get(field)!r}"
            )
    expected_cell_binding = {
        "competent_cell_vendor": "Vazyme",
        "competent_cell_name": "Fast-T1 Chemically Competent Cell",
        "competent_cell_catalog": "C505",
        "protocol_variant": "standard_30min_ice_high_efficiency_recovery",
        "mixing_method": "finger_flick_until_mixed",
        "vortex_allowed": False,
        "manual_only": True,
        "automation_mode": "manual_only",
    }
    for field, expected in expected_cell_binding.items():
        if transformation_parameters.get(field) != expected:
            raise ValueError(
                f"manifest competent-cell product binding mismatch: {field}={transformation_parameters.get(field)!r}"
            )
    assembly_product_ul = float(
        transformation_parameters.get("assembly_product_ul") or 0
    )
    competent_cells_ul = float(
        transformation_parameters.get("competent_cells_ul") or 0
    )
    max_product_fraction = float(
        transformation_parameters.get("max_assembly_product_fraction") or 0
    )
    if (
        min(assembly_product_ul, competent_cells_ul, max_product_fraction) <= 0
        or assembly_product_ul > competent_cells_ul * max_product_fraction
    ):
        raise ValueError(
            "ClonExpress II product exceeds the C505 competent-cell volume limit"
        )
    gibson_insert_fmol = float(gibson_parameters.get("insert_target_pmol") or 0)
    gibson_vector_fmol = float(gibson_parameters.get("vector_target_pmol") or 0)
    mass_factor = float(gibson_parameters.get("dsdna_mass_ng_per_pmol_bp") or 0)
    if min(gibson_insert_fmol, gibson_vector_fmol, mass_factor) <= 0:
        raise ValueError("manifest ClonExpress II molarity/mass parameters are required")
    # dsDNA molecular weight is ~650 g/mol/bp.  With pmol and bp the mass in
    # ng is pmol * bp * 0.65.  Keep display and volume formulas on this same
    # value so unit conversion cannot drift between two calculations.
    gibson_vector_ng = round(
        gibson_vector_fmol * linearized_vector_length_bp * mass_factor, 3
    )
    post_pcr_insert_length_bp = int(
        (manifest_vector.get("post_pcr_insert") or {}).get("length_bp") or 0
    )
    if primerize_schema_version == "primerize_pca.v2":
        if (
            target_scope != "expected_post_pcr_insert"
            or post_pcr_insert_length_bp != gene_length_bp
        ):
            raise ValueError(
                "primerize_pca.v2 Post-PCR insert must equal the physical PCA target"
            )
    elif post_pcr_insert_length_bp <= gene_length_bp:
        raise ValueError("Post-PCR insert must include both vector homology arms")
    gibson_insert_ng = round(
        gibson_insert_fmol * post_pcr_insert_length_bp * mass_factor, 3
    )
    if not math.isclose(
        gibson_vector_ng,
        float(gibson_parameters.get("vector_target_mass_ng") or 0),
        abs_tol=0.001,
    ) or not math.isclose(
        gibson_insert_ng,
        float(gibson_parameters.get("insert_target_mass_ng") or 0),
        abs_tol=0.001,
    ):
        raise ValueError("manifest ClonExpress II mass derivation is inconsistent")
    gibson_vector_formula = (
        f"X = {gibson_vector_ng:g} ÷ C_vector　　"
        f"(target mass = {gibson_vector_fmol:g} pmol × {linearized_vector_length_bp} bp "
        f"linearized backbone × {mass_factor:g} = "
        f"{gibson_vector_ng:g} ng)"
    )
    gibson_insert_formula = (
        f"Y = {gibson_insert_ng:g} ÷ C_insert　　"
        f"(target mass = {gibson_insert_fmol:g} pmol × {post_pcr_insert_length_bp} bp × {mass_factor:g} = "
        f"{gibson_insert_ng:g} ng)"
    )
    gibson_total_uL = float(gibson_parameters.get("reaction_volume_ul") or 0)
    gibson_exnase_uL = float(gibson_parameters.get("enzyme_ul") or 0)
    gibson_buffer_uL = float(gibson_parameters.get("buffer_ul") or 0)
    gibson_available_uL = gibson_total_uL - gibson_buffer_uL - gibson_exnase_uL
    gibson_water_formula = f"Vwater = {gibson_available_uL:g} - X - Y μL"

    correction_artifacts = [
        artifact
        for artifact in parameter_manifest.get("source_artifacts") or []
        if artifact.get("role") == "error_correction_plan"
    ]
    if len(correction_artifacts) != 1 or not correction_artifacts[0].get("sha256"):
        raise ValueError("exactly one hash-bound error-correction plan is required")

    return {
        "gene_name": gene_name,
        "gene_length_bp": gene_length_bp,
        "core_insert_length_bp": core_insert_length_bp or gene_length_bp,
        "core_insert_checksum": core_insert_checksum,
        "assembly_target_scope": target_scope,
        "primerize_schema_version": primerize_schema_version,
        "oligo_count": oligo_count,
        "vector_name": vector_name,
        "vector_length_bp": vector_length_bp,
        "vector": manifest_vector,
        "selection": selection_parameters,
        # static params
        "extension_sec": extension_sec,
        "pca_reaction_volume_uL": pca_reaction_volume_uL,
        "pca_cycles": pca_cycles,
        "pca_annealing_temp": f"{pca_annealing_c:g}°C",
        "oligo_pool_vol_uL": oligo_pool_vol_uL,
        "oligo_pool": pool_parameters,
        "colony_ext_sec": colony_ext_sec,
        "colony_cycles": colony_cycles,
        "colony_annealing_temp": colony_annealing_temp,
        "colony_annealing_note": colony_annealing_note,
        # systems
        "pca_system": {
            "total": pca_reaction_volume_uL, "phanta_flash": pca_master_mix_uL,
            "ddH2O": pca_ddH2O, "oligo_pool": pca_pool_input_uL
        },
        "pca_program": pca_parameters,
        "phase3": {
            "beads_uL": phase3_beads,
            "wash_etoh_uL": float(bead_parameters["wash_volume_ul"]),
            "wash_count": int(bead_parameters["wash_count"]),
            "elute_uL": float(bead_parameters["pca_elution_volume_ul"]),
            "recover_uL": float(bead_parameters["pca_recovery_volume_ul"]),
        },
        "bead_cleanup": bead_parameters,
        "slow_anneal": {
            "total_uL": sa_total_uL, "t7_buffer_uL": sa_t7_buffer_uL,
            "pca_product_formula": sa_formula,
            "target_ng": correction_target_ng,
            "max_pca_product_uL": correction_max_product_ul,
            "initial_temperature_c": correction_parameters.get("slow_anneal_initial_temperature_c"),
            "initial_seconds": correction_parameters.get("slow_anneal_initial_seconds"),
            "cool_temperature_c": correction_parameters.get("slow_anneal_cool_temperature_c"),
            "cool_seconds": correction_parameters.get("slow_anneal_cool_seconds"),
            "reanneal_temperature_c": correction_parameters.get("slow_anneal_reanneal_temperature_c"),
            "reanneal_seconds": correction_parameters.get("slow_anneal_reanneal_seconds"),
            "hold_temperature_c": correction_parameters.get("slow_anneal_hold_temperature_c"),
        },
        "error_correct": {
            "recommended": correction_recommended,
            "rounds": correction_rounds,
            "round_assessment": round_assessment,
            "total_uL": float(correction_parameters.get("digest_reaction_ul") or 0),
            "t7_buffer_uL": float(correction_parameters.get("digest_buffer_ul") or 0),
            "ddH2O_uL": float(correction_parameters.get("digest_water_ul") or 0),
            "sa_product_uL": float(correction_parameters.get("digest_slow_anneal_product_ul") or 0),
            "t7_endo_uL": float(correction_parameters.get("enzyme_ul") or 0),
            "enzyme_name": correction_parameters.get("enzyme_name"),
            "enzyme_concentration_u_per_ul": correction_parameters.get("enzyme_concentration_u_per_ul"),
            "digest_temperature_c": correction_parameters.get("digest_temperature_c"),
            "digest_seconds": correction_parameters.get("digest_seconds"),
            "inactivation_temperature_c": correction_parameters.get("inactivation_temperature_c"),
            "inactivation_seconds": correction_parameters.get("inactivation_seconds"),
            "hold_temperature_c": correction_parameters.get("digest_hold_temperature_c"),
        },
        "post_pcr": {
            "total": post_reaction_volume_uL,
            "phanta_flash": post_master_mix_uL,
            "ddH2O": post_pcr_ddH2O,
            "primer_f_uL": post_forward_uL,
            "primer_r_uL": post_reverse_uL,
            "ec_product_uL": post_template_uL,
        },
        "phase8": {
            "beads_uL": phase8_beads,
            "wash_etoh_uL": float(bead_parameters["wash_volume_ul"]),
            "wash_count": int(bead_parameters["wash_count"]),
            "elute_uL": float(bead_parameters["post_pcr_elution_volume_ul"]),
            "recover_uL": float(bead_parameters["post_pcr_recovery_volume_ul"]),
        },
        "gibson": {
            "total_uL": gibson_total_uL, "buffer_uL": gibson_buffer_uL,
            "exnase_uL": gibson_exnase_uL,
            "vector_formula": gibson_vector_formula,
            "insert_formula": gibson_insert_formula,
            "water_formula": gibson_water_formula,
            "vector_target_mass_ng": gibson_vector_ng,
            "insert_target_mass_ng": gibson_insert_ng,
            "vector_target_pmol": gibson_vector_fmol,
            "insert_target_pmol": gibson_insert_fmol,
            "dsdna_mass_ng_per_pmol_bp": mass_factor,
            "incubation_temperature_c": float(gibson_parameters["incubation_temperature_c"]),
            "incubation_minutes": int(gibson_parameters["incubation_minutes"]),
            "post_reaction_ice_cooling_minutes": int(gibson_parameters["post_reaction_ice_cooling_minutes"]),
            "transformation_deadline_minutes": int(gibson_parameters["transformation_deadline_minutes"]),
            "kit_vendor": gibson_parameters["kit_vendor"],
            "kit_name": gibson_parameters["kit_name"],
            "kit_catalog": gibson_parameters["kit_catalog"],
        },
        "colony_pcr": {
            "rapid_taq_uL": float(colony_parameters["rapid_taq_master_mix_ul"]),
            "primer_f_uL": float(colony_parameters["forward_primer_ul"]),
            "primer_r_uL": float(colony_parameters["reverse_primer_ul"]),
            "colony_lysis_uL": float(colony_parameters["water_ul"]),
            "total_uL": float(colony_parameters["reaction_volume_ul"]),
            "annealing_temp": colony_annealing_temp,
            "extension_sec": colony_ext_sec,
            "cycles": colony_cycles,
        },
        "colony_program": colony_parameters,
        "transformation": transformation_parameters,
        "correction_artifact": correction_artifacts[0],
    }


# ---------------------------------------------------------------------------
# Markdown document writer
# ---------------------------------------------------------------------------

def write_filled_protocol(
    params: dict,
    output_path: str,
    *,
    generated_date: str = "",
) -> None:
    p = params
    pca_program = p["pca_program"]
    bead = p["bead_cleanup"]
    colony_program = p["colony_program"]
    transformation = p["transformation"]
    now = generated_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    correction_enabled = p["error_correct"]["recommended"] is True
    round_assessment = p["error_correct"]["round_assessment"]
    if round_assessment.get("residual_risk_review_required") is True:
        correction_risk_disclosure = f"""
> **Residual fidelity-risk review required:** The deterministic risk assessment
> indicated **{round_assessment['assessed_rounds']} round(s)**, while this controlled
> protocol executes **{round_assessment['executable_rounds']} reviewed round(s)**.
> **{round_assessment['additional_rounds_not_executed']} additional round(s) are not
> executed** because an intermediate cleanup/re-amplification cycle is not
> productized. Protocol review must either accept this residual fidelity risk or
> stop for an expert-defined, separately reviewed multi-round workflow.
"""
    else:
        correction_risk_disclosure = ""
    if correction_enabled:
        correction_dynamic_row = (
            "| Slow-annealing PCA product (X μL) | See below | "
            "After Phase 4 Qubit quantification |"
        )
        correction_dynamic_section = f"""### Slow-Annealing PCA Product (X μL)

```
{p['slow_anneal']['pca_product_formula']}
```

"""
        correction_phase_section = f"""### Phase 4: Quantify the Purified PCA Product

- Measure **Tube#PCACLEAN** with a Qubit or equivalent fluorometer and record `C_PCA` in ng/μL.
- Calculate `X = {p['slow_anneal']['target_ng']:g} ÷ C_PCA` μL. Use X when X ≤ {p['slow_anneal']['max_pca_product_uL']:g} μL; otherwise use all {p['slow_anneal']['max_pca_product_uL']:g} μL and record the actual DNA mass.

### Phase 5: Slow-Annealing PCA Product ({p['slow_anneal']['total_uL']:g} μL)

| Component | Volume | Notes |
|------|------|------|
| T7 10x Reaction Buffer | {p['slow_anneal']['t7_buffer_uL']:g} μL | Step 1 |
| Purified PCA product | **X μL** (dynamic, ≤{p['slow_anneal']['max_pca_product_uL']:g} μL) | Step 2; target {p['slow_anneal']['target_ng']:g} ng |
| Nuclease-free water | to {p['slow_anneal']['total_uL']:g} μL | Step 3 |

Program: {p['slow_anneal']['initial_temperature_c']:g}°C for {int(p['slow_anneal']['initial_seconds']) // 60} min → {p['slow_anneal']['cool_temperature_c']:g}°C for {int(p['slow_anneal']['cool_seconds']) // 60} min → {p['slow_anneal']['reanneal_temperature_c']:g}°C for {int(p['slow_anneal']['reanneal_seconds']) // 60} min → hold at {p['slow_anneal']['hold_temperature_c']:g}°C

### Phase 6: T7 Error-Correction Reaction ({p['error_correct']['total_uL']:g} μL; one round)

| Component | Volume | Addition order |
|------|------|---------|
| T7 10x Reaction Buffer | {p['error_correct']['t7_buffer_uL']:g} μL | Step 1 |
| Nuclease-free water | {p['error_correct']['ddH2O_uL']:g} μL | Step 2 |
| Slow-annealed product (Tube#SA-MIX) | {p['error_correct']['sa_product_uL']:g} μL | Step 3 |
| {p['error_correct']['enzyme_name']} ({p['error_correct']['enzyme_concentration_u_per_ul']:g} U/μL) | {p['error_correct']['t7_endo_uL']:g} μL | Step 4 (**add last**) |
| **Total** | **{p['error_correct']['total_uL']:g} μL** | |

Program: {p['error_correct']['digest_temperature_c']:g}°C for {int(p['error_correct']['digest_seconds']) // 60} min → {p['error_correct']['inactivation_temperature_c']:g}°C for {int(p['error_correct']['inactivation_seconds']) // 60} min → hold at {p['error_correct']['hold_temperature_c']:g}°C

Decision artifact: `{p['correction_artifact']['path']}`; SHA256: `{p['correction_artifact']['sha256']}`; recommended=true, rounds=1.
{correction_risk_disclosure}
"""
        post_template_label = "Error-corrected product (Tube#EC-MIX)"
        day_one_flow = (
            "oligo preparation → PCA → purification → quantification → slow "
            "annealing → T7E1 correction → post-PCR → purification"
        )
        correction_stop_row = (
            "| After Phase 6 | Error-corrected product (Tube#EC-MIX) | "
            "-20°C for ≤1 week |"
        )
    else:
        correction_dynamic_row = ""
        correction_dynamic_section = ""
        correction_phase_section = f"""### Phases 4–6: Not Performed (Bound to `error_correction=false`)

- Standard phase numbering is retained for auditability; the approved route does not execute mismatch correction.
- Decision artifact: `{p['correction_artifact']['path']}`; SHA256: `{p['correction_artifact']['sha256']}`; recommended=false, rounds=0.
"""
        post_template_label = "Purified PCA product (Tube#PCACLEAN)"
        day_one_flow = "oligo preparation → PCA → purification → post-PCR → purification"
        correction_stop_row = ""

    md = f"""# {p['gene_name']} PCA Protocol — Resolved Parameters

> **Generated**: {now}
> **Based on**: protocol_parameter_manifest.json + PCA-SOP 20260123
> **Purpose**: Provide resolved values to the SOP generator in place of variable placeholders

---

## 1. Gene and Vector Parameters

| Parameter | Value |
|------|-----|
| Gene name (`gene_id`) | {p['gene_name']} |
| Biological core insert | {p['core_insert_length_bp']} bp |
| Physical PCA assembly target | {p['gene_length_bp']} bp ({p['assembly_target_scope']}) |
| Assembly strategy | PCA (polymerase cycling assembly) |
| Oligo count | {p['oligo_count']} |
| Vector name | {p['vector_name']} |
| Vector length | {p['vector_length_bp']} bp |
| Vector-sequence SHA256 | {p['vector']['sequence_sha256']} |
| Linearized-sequence SHA256 | {p['vector']['linearized_sequence_sha256']} |
| Linearization method/site | {p['vector']['linearization']['method']} / {p['vector']['linearization']['site_label']} |
| Left homology arm | {p['vector']['homology_arms']['left']['sequence']} ({p['vector']['homology_arms']['left']['length_bp']} bp; {p['vector']['homology_arms']['left']['primer_name']}) |
| Right homology arm | {p['vector']['homology_arms']['right']['sequence']} ({p['vector']['homology_arms']['right']['length_bp']} bp; {p['vector']['homology_arms']['right']['primer_name']}) |
| Selection marker | {p['selection']['marker_gene']} / {p['selection']['antibiotic']} {p['selection']['working_plate_concentration_ug_ml']:g} μg/mL |

---

## 2. Precomputed Parameters (Static, Resolved)

| Parameter | Calculated value | Basis |
|------|--------|---------|
| PCR extension at 72°C | **{p['extension_sec']} sec** | {p['gene_length_bp']} bp → {math.ceil(p['gene_length_bp']/1000)} kb → {pca_program['extension_seconds_per_kb']} sec/kb |
| 10 μM working solution per oligo | **{p['oligo_pool']['working_solution_volume_per_oligo_ul']:g} μL** | {p['oligo_pool']['source_concentration_um']:g} μM stock {p['oligo_pool']['stock_input_per_oligo_ul']:g} μL + water {p['oligo_pool']['working_dilution_water_per_oligo_ul']:g} μL; C1V1=C2V2 |
| Total Oligo Pool preparation volume | **{p['oligo_pool_vol_uL']} μL** | {p['oligo_count']} oligos × {p['oligo_pool']['aliquot_per_oligo_ul']:g} μL each (from {p['oligo_pool']['working_concentration_um']:g} μM working solutions; aggregate={p['oligo_pool']['target_concentration_um']:g} μM) |
| Colony-PCR extension at 72°C | **{p['colony_ext_sec']} sec** | {p['gene_length_bp']} bp → 15 sec/kb (Rapid Taq) |
| Colony-PCR annealing temperature | **{p['colony_annealing_temp']}** | {p['colony_annealing_note']} |

---

## 3. Dynamic Parameters (Measure and Calculate During the Experiment)

| Parameter | Formula | Resolution point |
|------|------|------------|
{correction_dynamic_row}
| ClonExpress II vector (X μL) | See below | Before Phase 9, after Qubit quantification |
| ClonExpress II insert (Y μL) | See below | Before Phase 9, after Qubit quantification |
| ClonExpress II ddH2O (Vwater) | {p['gibson']['water_formula']} | During Phase 9 reaction setup |

{correction_dynamic_section}
### ClonExpress II Vector (X μL)

```
{p['gibson']['vector_formula']}
```

### ClonExpress II Insert (Y μL)

```
{p['gibson']['insert_formula']}
```

---

## 4. Reaction Systems by Phase (Resolved Values)

### Phase 1: Confirm Oligo Stocks and Prepare 10 μM Working Solutions and Pool

- **S1-2 manual hard gate:** For dry oligos, read each tube-label amount in nmol, reconstitute with `label nmol × {p['oligo_pool']['stock_reconstitution_ul_per_label_nmole']:g} μL`, and record a {p['oligo_pool']['source_concentration_um']:g} μM stock. For existing stocks, manually confirm and record a concentration of {p['oligo_pool']['source_concentration_um']:g} μM. Do not continue until confirmation is complete.
- Per-oligo working solution: mix {p['oligo_pool']['stock_input_per_oligo_ul']:g} μL stock with {p['oligo_pool']['working_dilution_water_per_oligo_ul']:g} μL nuclease-free water to obtain {p['oligo_pool']['working_solution_volume_per_oligo_ul']:g} μL at {p['oligo_pool']['working_concentration_um']:g} μM. Retain and track every tube separately.
- Transfer {p['oligo_pool']['aliquot_per_oligo_ul']:g} μL from each {p['oligo_pool']['working_concentration_um']:g} μM working solution into the pool. Total pool volume is {p['oligo_pool_vol_uL']:g} μL; aggregate total oligo concentration={p['oligo_pool']['target_concentration_um']:g} μM; per-oligo concentration={p['oligo_pool']['per_oligo_final_concentration_um']:g} μM.
- Pool volume must not exceed the working capacity of {p['oligo_pool']['pool_container_working_capacity_ul']:g} μL (nominal capacity {p['oligo_pool']['pool_container_nominal_capacity_ul']:g} μL; maximum fill fraction {p['oligo_pool']['pool_container_max_fill_fraction']:g}).
- Retain the first and last oligo working solutions as the hash-bound F/R working solutions for post-PCR and colony PCR. Do not substitute the pool.

### Phase 2: PCA Amplification ({p['pca_system']['total']:g} μL)

| Component | Volume | Addition order |
|------|------|---------|
| Vazyme 2× Phanta Flash Master Mix (P510, non-dye) | {p['pca_system']['phanta_flash']} μL | Step 1 (add first) |
| ddH2O / nuclease-free water | {p['pca_system']['ddH2O']} μL | Step 2 |
| Oligo Pool ({p['oligo_pool']['target_concentration_um']:g} μM equimolar mixture) | {p['pca_system']['oligo_pool']} μL | Step 3 (add last) |
| **Total** | **{p['pca_system']['total']} μL** | |

PCR program ({p['pca_cycles']} cycles): initial denaturation at {pca_program['initial_denaturation_temperature_c']:g}°C for {pca_program['initial_denaturation_seconds']:g}s → [{pca_program['denaturation_temperature_c']:g}°C for {pca_program['denaturation_seconds']:g}s / {p['pca_annealing_temp']} for {pca_program['annealing_seconds']:g}s / {pca_program['extension_temperature_c']:g}°C for **{p['extension_sec']}** sec] × {p['pca_cycles']} → {pca_program['final_extension_temperature_c']:g}°C for {pca_program['final_extension_seconds']:g}s → hold at {pca_program['hold_temperature_c']:g}°C

### Phase 3: Bead Purification of the PCA Product

| Step | Parameter |
|------|------|
| Beads (MGI MGIEasy DNA Clean Beads, 1000005278, 8 mL) | {p['phase3']['beads_uL']:g} μL (sample {p['pca_system']['total']:g} μL × {bead['bead_to_sample_ratio']:g}×) |
| {bead['ethanol_percent']:g}% ethanol wash | {p['phase3']['wash_etoh_uL']:g} μL × {p['phase3']['wash_count']} |
| Elution volume (nuclease-free water) | {p['phase3']['elute_uL']} μL |
| Collected eluate | **{p['phase3']['recover_uL']} μL** |

{correction_phase_section}

### Phase 7: Post-PCR Amplification ({p['post_pcr']['total']:g} μL)

| Component | Volume | Addition order |
|------|------|---------|
| Vazyme 2× Phanta Flash Master Mix (P510, non-dye) | {p['post_pcr']['phanta_flash']} μL | Step 1 |
| Nuclease-free water | {p['post_pcr']['ddH2O']} μL | Step 2 |
| Primer F ({p['oligo_pool']['working_concentration_um']:g} μM; {p['vector']['homology_arms']['left']['primer_name']} working solution) | {p['post_pcr']['primer_f_uL']} μL | Step 3 |
| Primer R ({p['oligo_pool']['working_concentration_um']:g} μM; {p['vector']['homology_arms']['right']['primer_name']} working solution) | {p['post_pcr']['primer_r_uL']} μL | Step 4 |
| {post_template_label} | {p['post_pcr']['ec_product_uL']} μL | Step 5 (**add last; smallest volume**) |
| **Total** | **{p['post_pcr']['total']} μL** | |

PCR program (same as PCA): {pca_program['initial_denaturation_temperature_c']:g}°C for {pca_program['initial_denaturation_seconds']:g}s → [{pca_program['denaturation_temperature_c']:g}°C for {pca_program['denaturation_seconds']:g}s / {p['pca_annealing_temp']} for {pca_program['annealing_seconds']:g}s / {pca_program['extension_temperature_c']:g}°C for **{p['extension_sec']}** sec] × {p['pca_cycles']} → {pca_program['final_extension_temperature_c']:g}°C for {pca_program['final_extension_seconds']:g}s → hold at {pca_program['hold_temperature_c']:g}°C

### Phase 8: Bead Purification of the Post-PCR Product

| Step | Parameter | Difference from Phase 3 |
|------|------|------------|
| Bead volume | {p['phase8']['beads_uL']:.0f} μL | Same |
| {bead['ethanol_percent']:g}% ethanol wash | {p['phase8']['wash_etoh_uL']:g} μL × {p['phase8']['wash_count']} | Same |
| Elution volume (nuclease-free water) | **{p['phase8']['elute_uL']:g} μL** | Phase 3 uses {p['phase3']['elute_uL']:g} μL |
| Collected eluate | **{p['phase8']['recover_uL']:g} μL** | Phase 3 collects {p['phase3']['recover_uL']:g} μL |

### Phase 9: Vazyme ClonExpress II Assembly ({p['gibson']['total_uL']:g} μL; {p['gibson']['kit_catalog']})

- **S0-VECTOR manual hard prerequisite:** Confirm that the available linearized {p['vector_name']} exactly matches the hash-bound artifact and that the linearization method/site is {p['vector']['linearization']['method']} / {p['vector']['linearization']['site_label']}. Complete integrity QC and measure and record C_vector. Do not enter this phase before confirmation; this SOP does not perform vector linearization.

| Component | Volume | Notes |
|------|------|------|
| 5× CE II Buffer | {p['gibson']['buffer_uL']} μL | Step 1 |
| Linearized vector ({p['vector_name']}) | **X μL** (dynamic) | Step 2 |
| PCA post-PCR product (insert) | **Y μL** (dynamic) | Step 3 |
| Nuclease-free water | **Vwater μL** (dynamic) | Step 4 |
| Exnase II | {p['gibson']['exnase_uL']} μL | Step 5 (**add last**) |
| **Total** | **{p['gibson']['total_uL']} μL** | |

Program: {p['gibson']['incubation_temperature_c']:g}°C for {p['gibson']['incubation_minutes']} min (ClonExpress II reaction). Cool on ice for {p['gibson']['post_reaction_ice_cooling_minutes']} min, then complete transformation within {p['gibson']['transformation_deadline_minutes']} min after the reaction ends.

### Phase 10: Competent-Cell Transformation

| Parameter | Value |
|------|-----|
| ClonExpress II product | Add {transformation['assembly_product_ul']:g} μL to {transformation['competent_cells_ul']:g} μL {transformation['competent_cell_vendor']} {transformation['competent_cell_name']} ({transformation['competent_cell_catalog']}) |
| Ice incubation | {transformation['ice_incubation_minutes']} min |
| Heat shock | Exactly {transformation['heat_shock_seconds']} sec at {transformation['heat_shock_temperature_c']:g}°C |
| Recovery medium | {transformation['recovery_medium_ul']:g} μL antibiotic-free LB broth |
| Recovery | {transformation['recovery_temperature_c']:g}°C, {transformation['recovery_rpm']} rpm, {transformation['recovery_minutes']} min |
| Plating volume | {transformation['plate_volume_ul']:g} μL |
| Mixing | **Manual only**; gently finger-flick until mixed. Do not vortex or pipette-mix competent cells. |
| Selection plate | {p['selection']['antibiotic']} {p['selection']['working_plate_concentration_ug_ml']:g} μg/mL (marker={p['selection']['marker_gene']}) |
| Plate incubation | {transformation['plate_incubation_temperature_c']:g}°C for {transformation['plate_incubation_min_hours']}–{transformation['plate_incubation_max_hours']} h |

### Phase 11: Colony PCR ({p['colony_pcr']['total_uL']:g} μL per Colony)

- **S11-0 manual hard gate:** After plate incubation, enter the number of colonies to screen as `N_colonies` and confirm the positive control, negative control, and master-mix dead-volume/excess strategy. Do not generate or execute liquid-handling actions before confirmation.
- Reaction-count formula: `N_colonies + positive_control + negative_control`. One target gene never implies screening only one colony. Generate containers dynamically as **Tube#COLPCR001…N**, **Tube#COLPCR-POS**, and **Tube#COLPCR-NEG**.

| Component | Volume |
|------|------|
| Vazyme 2× Rapid Taq Master Mix (P222) | {p['colony_pcr']['rapid_taq_uL']} μL |
| Primer F ({p['oligo_pool']['working_concentration_um']:g} μM) | {p['colony_pcr']['primer_f_uL']} μL |
| Primer R ({p['oligo_pool']['working_concentration_um']:g} μM) | {p['colony_pcr']['primer_r_uL']} μL |
| Pre-added colony lysis water | {p['colony_pcr']['colony_lysis_uL']} μL |
| **Total** | **{p['colony_pcr']['total_uL']} μL** |

PCR program: {colony_program['initial_denaturation_temperature_c']:g}°C for {colony_program['initial_denaturation_seconds']}s (cell lysis) → [{colony_program['denaturation_temperature_c']:g}°C for {colony_program['denaturation_seconds']}s / **{p['colony_pcr']['annealing_temp']}** for {colony_program['annealing_seconds']}s / {colony_program['extension_temperature_c']:g}°C for **{p['colony_pcr']['extension_sec']}** s] × {p['colony_pcr']['cycles']} → {colony_program['final_extension_temperature_c']:g}°C for {colony_program['final_extension_seconds']}s → hold at {colony_program['hold_temperature_c']:g}°C

---

## 5. Experimental Schedule

| Day | Phases | Duration |
|----|------|------|
| **Day 1** | Phases 1–8 ({day_one_flow}) | ~10 h |
| **Day 2** | Phases 9–11 (ClonExpress II → transformation → overnight culture → colony PCR → electrophoresis → sequencing) | ~5 h plus overnight incubation |

---

## 6. Optional Stop Points (Recommended Overnight Storage)

| Location | Product | Storage condition |
|------|------|---------|
| After Phase 1 | Oligo Pool | {p['oligo_pool']['storage_temperature_c']:g}°C |
| After Phase 3 | Purified PCA product | {bead['product_storage_temperature_c']:g}°C for ≤{bead['product_storage_max_days']} days |
{correction_stop_row}
| After Phase 8 | Purified post-PCR product | {bead['product_storage_temperature_c']:g}°C for ≤{bead['product_storage_max_days']} days |
| Day 1 / Day 2 boundary | Incubate the plate overnight | {transformation['plate_incubation_temperature_c']:g}°C |

---

*Automatically generated by BioX Studio AIO Agent · fill_protocol.py*
"""

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(md.strip())


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Fill PCA protocol parameters from design_handoff.json"
    )
    parser.add_argument("--workspace", required=True,
                        help="Workspace directory containing design_handoff.json")
    parser.add_argument("--output", default="",
                        help="Output path for filled_protocol.md (default: workspace/filled_protocol.md)")
    parser.add_argument(
        "--parameter-manifest",
        required=True,
        help="Ready protocol_parameter_manifest.json produced by design-to-protocol",
    )
    parser.add_argument(
        "--vector-name",
        default="",
        help="Deprecated assertion; when present it must exactly match the ready manifest",
    )
    parser.add_argument(
        "--vector-length",
        type=int,
        default=0,
        help="Deprecated assertion; when present it must exactly match the ready manifest",
    )
    args = parser.parse_args()

    handoff_path = os.path.join(args.workspace, "design_handoff.json")
    if not os.path.isfile(handoff_path):
        print(json.dumps({
            "error": f"design_handoff.json not found at {handoff_path}",
            "hint": "Run oligo-order skill first to generate design_handoff.json"
        }))
        sys.exit(1)

    with open(handoff_path, "r", encoding="utf-8") as f:
        handoff = json.load(f)

    manifest_path = os.path.abspath(args.parameter_manifest)
    workspace_path = os.path.abspath(args.workspace)
    try:
        if os.path.commonpath([manifest_path, workspace_path]) != workspace_path:
            raise ValueError("parameter manifest must stay inside workspace")
        with open(manifest_path, "r", encoding="utf-8") as f:
            parameter_manifest = json.load(f)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)

    # Legacy flags are assertions only.  A CLI string must never replace the
    # hash-bound vector/junction identity in a ready parameter manifest.
    manifest_vector = parameter_manifest.get("vector") or {}
    if args.vector_name and args.vector_name != manifest_vector.get("name"):
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": "--vector-name conflicts with the hash-bound ready manifest",
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)
    if args.vector_length and args.vector_length != int(
        manifest_vector.get("length_bp") or 0
    ):
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": "--vector-length conflicts with the hash-bound ready manifest",
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    try:
        params = compute_params(handoff, parameter_manifest)
    except (TypeError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)

    output_path = args.output or os.path.join(args.workspace, "filled_protocol.md")
    write_filled_protocol(params, output_path)

    result = {
        "status": "success",
        "summary": (
            f"PCA protocol parameters resolved for {params['gene_name']} "
            f"({params['gene_length_bp']} bp physical PCA target; "
            f"{params['core_insert_length_bp']} bp biological core; "
            f"{params['oligo_count']} oligos)"
            + (
                "; risk assessment indicated "
                f"{params['error_correct']['round_assessment']['assessed_rounds']} "
                "correction rounds, but the controlled protocol executes 1; "
                "the unexecuted additional round requires residual-risk review"
                if params["error_correct"]["round_assessment"].get(
                    "residual_risk_review_required"
                )
                else ""
            )
        ),
        "output_file": output_path,
        "gene_name": params["gene_name"],
        "gene_length_bp": params["gene_length_bp"],
        "core_insert_length_bp": params["core_insert_length_bp"],
        "oligo_count": params["oligo_count"],
        "vector_name": params["vector_name"],
        "static_params": {
            "pcr_extension_sec": params["extension_sec"],
            "oligo_pool_vol_uL": params["oligo_pool_vol_uL"],
            "colony_pcr_annealing": params["colony_annealing_temp"],
            "colony_pcr_extension_sec": params["colony_ext_sec"],
        },
        "dynamic_params": {
            **(
                {"slow_anneal_pca_vol": "X = 600 ÷ C_PCA (μL)"}
                if params["error_correct"]["recommended"]
                else {}
            ),
            "gibson_vector_vol": params["gibson"]["vector_formula"],
            "gibson_insert_vol": params["gibson"]["insert_formula"],
        },
        "error_correction": {
            "recommended": params["error_correct"]["recommended"],
            "rounds": params["error_correct"]["rounds"],
            "round_assessment": params["error_correct"]["round_assessment"],
            "included_in_protocol": params["error_correct"]["recommended"],
        },
        "critical_differences": {
            "phase3_elute_uL": params["phase3"]["elute_uL"],
            "phase8_elute_uL": params["phase8"]["elute_uL"],
            "note": "Phase 3/8 elution values come from the hash-bound parameter manifest"
        }
    }

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
