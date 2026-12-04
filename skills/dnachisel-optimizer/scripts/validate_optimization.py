#!/usr/bin/env python3
"""Validate codon optimization results for quality and correctness.

Usage:
    python validate_optimization.py --input /path/to/optimization_results.json
    python validate_optimization.py --input /path/to/optimized.fasta --original /path/to/original.fasta
"""

import argparse
import hashlib
import json
import math
import os
import re
import sys
from pathlib import Path

try:
    from Bio.Seq import Seq
    from Bio import SeqIO
    HAS_BIO = True
except ImportError:
    HAS_BIO = False


# E. coli K12 codon relative adaptiveness (w) values for CAI (Sharp & Li 1987)
_ECOLI_W = {
    "TTT": 0.296, "TTC": 1.000, "TTA": 0.064, "TTG": 0.064,
    "CTT": 0.042, "CTC": 0.037, "CTA": 0.007, "CTG": 1.000,
    "ATT": 0.185, "ATC": 1.000, "ATA": 0.003, "ATG": 1.000,
    "GTT": 1.000, "GTC": 0.066, "GTA": 0.495, "GTG": 0.221,
    "TAT": 0.239, "TAC": 1.000, "CAT": 0.291, "CAC": 1.000,
    "CAA": 0.124, "CAG": 1.000, "AAT": 0.051, "AAC": 1.000,
    "AAA": 1.000, "AAG": 0.253, "GAT": 0.434, "GAC": 1.000,
    "GAA": 1.000, "GAG": 0.259, "TCT": 1.000, "TCC": 0.744,
    "TCA": 0.077, "TCG": 0.017, "CCT": 0.070, "CCC": 0.012,
    "CCA": 0.135, "CCG": 1.000, "ACT": 0.965, "ACC": 1.000,
    "ACA": 0.076, "ACG": 0.099, "GCT": 0.586, "GCC": 0.122,
    "GCA": 0.586, "GCG": 1.000, "TGT": 0.500, "TGC": 1.000,
    "TGG": 1.000, "CGT": 1.000, "CGC": 0.356, "CGA": 0.004,
    "CGG": 0.004, "AGT": 0.085, "AGC": 0.410, "AGA": 0.004,
    "AGG": 0.002, "GGT": 1.000, "GGC": 0.724, "GGA": 0.010,
    "GGG": 0.013,
}

_REVIEW_CONTRACT_PATH = Path(__file__).resolve().parent.parent / "contracts" / "review_interactions.v1.json"
_REVIEW_CONTRACT_RELATIVE_PATH = "skills/dnachisel-optimizer/contracts/review_interactions.v1.json"
_REVIEW_CONTRACT_ID = "dnachisel-optimizer.review-interactions.v1"
_SHA256_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")

_IDENTITY_REVIEW_FIELDS = (
    "schema_version",
    "identity_path",
    "identity_artifact_sha256",
    "requested_target",
    "selection_status",
    "requires_sequence_confirmation",
    "selected_sequence_kind",
    "selected_sequence_role",
    "selected_sequence_sha256",
    "source_accession",
)
_LINEAGE_REVIEW_FIELDS = (
    "id",
    "source_sequence_kind",
    "source_sequence_sha256",
    "input_sequence_sha256",
    "output_sequence_sha256",
    "identity_selected_sequence_sha256",
    "protein_to_dna_derivation",
)
_REPRODUCIBILITY_REVIEW_FIELDS = (
    "schema_version",
    "random_seed",
    "seed_source",
    "rng_backend",
    "dnachisel_version",
    "numpy_version",
)


def _review_interaction(interaction_id):
    content = _REVIEW_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    interaction = (payload.get("interactions") or {}).get(interaction_id)
    if (
        payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _REVIEW_CONTRACT_ID
        or payload.get("owner_skill") != "dnachisel-optimizer"
        or not isinstance(interaction, dict)
        or interaction.get("kind") != "review"
        or interaction.get("review_type") != "optimization_review"
    ):
        raise ValueError("optimization_review_contract_invalid")
    binding = {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _REVIEW_CONTRACT_ID,
        "interaction_id": interaction_id,
        "owner_skill": "dnachisel-optimizer",
        "path": _REVIEW_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }
    return interaction, binding


def _normalized_sequence_sha256(sequence):
    normalized = re.sub(r"\s+", "", str(sequence or "")).upper()
    return "sha256:" + hashlib.sha256(normalized.encode("ascii")).hexdigest()


def _positive_int(value, field):
    if isinstance(value, bool):
        raise ValueError(f"protein-to-DNA derivation {field} is invalid")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"protein-to-DNA derivation {field} is invalid"
        ) from None
    if parsed <= 0:
        raise ValueError(f"protein-to-DNA derivation {field} is invalid")
    return parsed


def _validated_protein_to_dna_derivation(
    *,
    lineage_item,
    result_item,
    organism,
    selected_sequence_kind,
    selected_sequence_sha256,
):
    """Validate the explicit protein-identity -> DNA-design edge."""

    source_kind = str(lineage_item.get("source_sequence_kind") or "").casefold()
    lineage_derivation = lineage_item.get("protein_to_dna_derivation")
    result_derivation = result_item.get("protein_to_dna_derivation")
    if source_kind != "protein":
        if lineage_derivation not in (None, {}) or result_derivation not in (None, {}):
            raise ValueError(
                "DNA optimization lineage must not claim a protein-to-DNA derivation"
            )
        return None

    if str(selected_sequence_kind or "").casefold() != "protein":
        raise ValueError(
            "protein optimization lineage requires an approved protein identity binding"
        )
    if _SHA256_RE.fullmatch(str(selected_sequence_sha256 or "")) is None:
        raise ValueError(
            "protein optimization lineage requires an approved protein identity hash"
        )
    if not isinstance(lineage_derivation, dict) or not lineage_derivation:
        raise ValueError("protein optimization lineage is missing protein-to-DNA derivation")
    if not isinstance(result_derivation, dict) or not result_derivation:
        raise ValueError("protein optimization result is missing protein-to-DNA derivation")
    if result_derivation != lineage_derivation:
        raise ValueError(
            "protein-to-DNA derivation conflicts between result and sequence lineage"
        )
    if lineage_derivation.get("schema_version") != "protein_to_dna_derivation.v1":
        raise ValueError("protein-to-DNA derivation schema is invalid")
    if lineage_derivation.get("kind") != "reverse_translation":
        raise ValueError("protein-to-DNA derivation kind is invalid")
    if (
        lineage_derivation.get("method")
        != "standard_codon_table_first_codon.v1"
    ):
        raise ValueError("protein-to-DNA derivation method is invalid")

    derivation_organism = str(lineage_derivation.get("organism") or "")
    if not organism or derivation_organism != organism:
        raise ValueError("protein-to-DNA derivation organism conflicts with optimizer")

    source_hash = str(lineage_derivation.get("source_protein_sha256") or "")
    derived_hash = str(lineage_derivation.get("derived_dna_sha256") or "")
    if _SHA256_RE.fullmatch(source_hash) is None:
        raise ValueError("protein-to-DNA derivation source protein hash is invalid")
    if _SHA256_RE.fullmatch(derived_hash) is None:
        raise ValueError("protein-to-DNA derivation derived DNA hash is invalid")
    if source_hash != str(lineage_item.get("source_sequence_sha256") or ""):
        raise ValueError(
            "protein-to-DNA derivation source hash conflicts with sequence lineage"
        )
    if source_hash != str(result_item.get("source_sequence_sha256") or ""):
        raise ValueError(
            "protein-to-DNA derivation source hash conflicts with optimization result"
        )
    if source_hash != selected_sequence_sha256:
        raise ValueError(
            "protein-to-DNA derivation source hash conflicts with approved identity"
        )
    if derived_hash != str(lineage_item.get("input_sequence_sha256") or ""):
        raise ValueError(
            "protein-to-DNA derivation derived hash conflicts with optimizer input"
        )
    if derived_hash != str(result_item.get("input_sequence_sha256") or ""):
        raise ValueError(
            "protein-to-DNA derivation derived hash conflicts with optimization result"
        )
    if str(result_item.get("source_sequence_kind") or "").casefold() != "protein":
        raise ValueError(
            "protein-to-DNA derivation conflicts with optimization result molecule kind"
        )

    source_length = _positive_int(
        lineage_derivation.get("source_protein_length"),
        "source_protein_length",
    )
    derived_length = _positive_int(
        lineage_derivation.get("derived_dna_length"),
        "derived_dna_length",
    )
    result_source_length = _positive_int(
        result_item.get("source_sequence_length"),
        "result source_sequence_length",
    )
    result_input_length = _positive_int(
        result_item.get("original_length"),
        "result original_length",
    )
    if source_length != result_source_length:
        raise ValueError(
            "protein-to-DNA derivation source length conflicts with optimization result"
        )
    if derived_length != result_input_length or derived_length != source_length * 3:
        raise ValueError(
            "protein-to-DNA derivation lengths are inconsistent with reverse translation"
        )
    return dict(lineage_derivation)


def _review_metadata_projection(metadata, sequences):
    """Return bounded, cross-checked optimizer provenance for the review card."""

    if metadata.get("schema_version") != "dnachisel_optimization.v2":
        return {}

    projection = {}
    identity = metadata.get("identity_binding")
    selected_sequence_sha256 = None
    selected_sequence_kind = None
    if identity not in (None, {}):
        if not isinstance(identity, dict):
            raise ValueError("optimization identity_binding must be an object")
        if identity.get("schema_version") != "dnachisel.identity_binding.v1":
            raise ValueError("optimization identity_binding schema is invalid")
        selected_sequence_sha256 = str(
            identity.get("selected_sequence_sha256") or ""
        )
        selected_sequence_kind = str(
            identity.get("selected_sequence_kind") or ""
        ).casefold()
        if _SHA256_RE.fullmatch(selected_sequence_sha256) is None:
            raise ValueError("optimization identity_binding selected hash is invalid")
        identity_artifact_sha256 = identity.get("identity_artifact_sha256")
        if identity_artifact_sha256 not in (None, "") and _SHA256_RE.fullmatch(
            str(identity_artifact_sha256)
        ) is None:
            raise ValueError("optimization identity artifact hash is invalid")
        projected_identity = {
            field: identity[field]
            for field in _IDENTITY_REVIEW_FIELDS
            if field in identity and identity[field] is not None
        }
        receipt = identity.get("approval_receipt")
        if receipt not in (None, {}):
            if not isinstance(receipt, dict):
                raise ValueError("optimization approval_receipt must be an object")
            projected_identity["approval_receipt"] = {
                field: receipt[field]
                for field in ("status", "path", "sha256")
                if field in receipt and receipt[field] is not None
            }
            receipt_sha256 = receipt.get("sha256")
            if receipt_sha256 not in (None, "") and _SHA256_RE.fullmatch(
                str(receipt_sha256)
            ) is None:
                raise ValueError("optimization approval receipt hash is invalid")
        projection["identity_binding"] = projected_identity

    lineage = metadata.get("sequence_lineage")
    if lineage not in (None, []):
        if not isinstance(lineage, list) or not all(
            isinstance(item, dict) for item in lineage
        ):
            raise ValueError("optimization sequence_lineage must be a list of objects")
        sequences_by_id = {}
        for sequence in sequences:
            sequence_id = str(sequence.get("id") or "")
            if not sequence_id or sequence_id in sequences_by_id:
                raise ValueError("optimized sequence identifiers are missing or duplicated")
            sequences_by_id[sequence_id] = sequence
        results = metadata.get("results")
        if not isinstance(results, list) or not all(
            isinstance(item, dict) for item in results
        ):
            raise ValueError("optimization results must be a list of objects")
        results_by_id = {}
        for result in results:
            result_id = str(result.get("id") or "")
            if not result_id or result_id in results_by_id:
                raise ValueError("optimization result identifiers are missing or duplicated")
            results_by_id[result_id] = result
        if set(results_by_id) != set(sequences_by_id):
            raise ValueError("optimization results do not cover every optimized sequence")
        if len(lineage) != len(sequences_by_id):
            raise ValueError(
                "optimization sequence_lineage does not cover every optimized sequence"
            )

        projected_lineage = []
        lineage_ids = set()
        for item in lineage:
            sequence_id = str(item.get("id") or "")
            if sequence_id in lineage_ids or sequence_id not in sequences_by_id:
                raise ValueError("optimization lineage does not match an optimized sequence")
            lineage_ids.add(sequence_id)
            source_kind = str(item.get("source_sequence_kind") or "").casefold()
            if source_kind not in {"dna", "protein"}:
                raise ValueError("optimization lineage source sequence kind is invalid")
            if selected_sequence_kind and source_kind != selected_sequence_kind:
                raise ValueError(
                    "optimization lineage molecule kind does not match the approved identity"
                )
            for field in (
                "source_sequence_sha256",
                "input_sequence_sha256",
                "output_sequence_sha256",
            ):
                if _SHA256_RE.fullmatch(str(item.get(field) or "")) is None:
                    raise ValueError(f"optimization lineage {field} is invalid")
            result_item = results_by_id[sequence_id]
            for field in (
                "source_sequence_sha256",
                "input_sequence_sha256",
                "output_sequence_sha256",
            ):
                result_value = result_item.get(field)
                if result_value not in (None, "") and str(result_value) != str(
                    item.get(field) or ""
                ):
                    raise ValueError(
                        f"optimization result {field} conflicts with sequence lineage"
                    )
            try:
                actual_output_sha256 = _normalized_sequence_sha256(
                    sequences_by_id[sequence_id].get("sequence")
                )
            except (UnicodeEncodeError, UnicodeError) as exc:
                raise ValueError("optimized sequence is not ASCII DNA") from exc
            if str(item.get("output_sequence_sha256") or "").lower() != (
                actual_output_sha256
            ):
                raise ValueError(
                    "optimization lineage output hash does not match the optimized sequence"
                )
            if selected_sequence_sha256:
                lineage_identity_sha256 = str(
                    item.get("identity_selected_sequence_sha256") or ""
                ).lower()
                source_sequence_sha256 = str(
                    item.get("source_sequence_sha256") or ""
                ).lower()
                if (
                    lineage_identity_sha256 != selected_sequence_sha256
                    or source_sequence_sha256 != selected_sequence_sha256
                ):
                    raise ValueError(
                        "optimization lineage does not match the approved identity hash"
                    )
                if (
                    str(item.get("source_sequence_kind") or "").casefold() == "dna"
                    and str(item.get("input_sequence_sha256") or "").lower()
                    != selected_sequence_sha256
                ):
                    raise ValueError(
                        "optimization DNA input hash does not match the approved identity hash"
                    )
            derivation = _validated_protein_to_dna_derivation(
                lineage_item=item,
                result_item=result_item,
                organism=str(metadata.get("organism") or ""),
                selected_sequence_kind=selected_sequence_kind,
                selected_sequence_sha256=selected_sequence_sha256,
            )
            if derivation is not None:
                item = dict(item)
                item["protein_to_dna_derivation"] = derivation
            projected_lineage.append(
                {
                    field: item[field]
                    for field in _LINEAGE_REVIEW_FIELDS
                    if field in item and item[field] is not None
                }
            )
        if lineage_ids != set(sequences_by_id):
            raise ValueError(
                "optimization sequence_lineage does not cover every optimized sequence"
            )
        projection["sequence_lineage"] = projected_lineage
    elif selected_sequence_sha256:
        raise ValueError("approved optimization identity is missing sequence_lineage")

    reproducibility = metadata.get("reproducibility")
    if reproducibility not in (None, {}):
        if not isinstance(reproducibility, dict):
            raise ValueError("optimization reproducibility must be an object")
        if reproducibility.get("schema_version") != "dnachisel.reproducibility.v1":
            raise ValueError("optimization reproducibility schema is invalid")
        seed = reproducibility.get("random_seed")
        if not isinstance(seed, int) or isinstance(seed, bool):
            raise ValueError("optimization reproducibility random_seed is invalid")
        projection["reproducibility"] = {
            field: reproducibility[field]
            for field in _REPRODUCIBILITY_REVIEW_FIELDS
            if field in reproducibility and reproducibility[field] is not None
        }

    return projection


def make_check(name, passed, severity, message, value=None, threshold=None):
    c = {"name": name, "pass": passed, "severity": severity, "message": message}
    if value is not None:
        c["value"] = value
    if threshold is not None:
        c["threshold"] = threshold
    return c


def gc_content(seq):
    if not seq:
        return 0
    s = seq.upper()
    return (s.count("G") + s.count("C")) / len(s)


def find_sites(seq, patterns):
    """Find all occurrences of patterns in seq (both strands)."""
    seq = seq.upper()
    positions = []
    for pat in patterns:
        for i in range(len(seq) - len(pat) + 1):
            if seq[i:i + len(pat)] == pat:
                positions.append((pat, i))
    return positions


def load_sequences(filepath):
    """Load sequences from JSON or FASTA, return list of {id, sequence, original_sequence?}."""
    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".json":
        with open(filepath) as f:
            data = json.load(f)
        results = data.get("results", [])
        if results:
            return [{"id": r.get("id", "seq"), "sequence": r.get("optimized_sequence", ""),
                      "original_sequence": r.get("original_sequence", ""),
                      "original_length": r.get("original_length", 0)} for r in results]
        # Fallback: maybe it's a single-sequence format
        if "optimized_sequence" in data:
            return [{"id": data.get("id", "seq"), "sequence": data["optimized_sequence"],
                      "original_sequence": data.get("original_sequence", "")}]
        return []
    else:  # FASTA
        seqs = []
        for record in SeqIO.parse(filepath, "fasta"):
            seqs.append({"id": record.id, "sequence": str(record.seq)})
        return seqs


def load_originals(filepath):
    """Load original sequences from FASTA or JSON, return dict {id: protein_sequence}."""
    if not filepath or not os.path.isfile(filepath):
        return {}
    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".json":
        with open(filepath) as f:
            data = json.load(f)
        results = data.get("results", [])
        return {r.get("id", "seq"): r.get("sequence", r.get("original_sequence", "")) for r in results}
    originals = {}
    for record in SeqIO.parse(filepath, "fasta"):
        originals[record.id] = str(record.seq)
    return originals


def _identifier_tokens(identifier):
    """Return conservative aliases for a FASTA/result identifier."""

    raw = str(identifier or "").strip().lower()
    if not raw:
        return set()
    tokens = {raw}
    for token in re.split(r"[|,;\s]+", raw):
        token = token.strip()
        if not token:
            continue
        tokens.add(token)
        if ":" in token:
            tokens.add(token.rsplit(":", 1)[-1])
    return tokens


def _matching_original(sequence_id, originals, *, sequence_count):
    """Match optimizer ids to canonical FASTA headers without substrings.

    Resolver FASTA headers carry provenance after the stable gene slug, for
    example ``egfp|EGFP|source:MN968806`` while the optimizer result id is
    simply ``egfp``. Exact token intersection preserves that binding. A
    single-record fallback is safe only for a single optimized sequence.
    """

    if sequence_id in originals:
        return originals[sequence_id]
    requested_tokens = _identifier_tokens(sequence_id)
    matches = {
        sequence
        for identifier, sequence in originals.items()
        if requested_tokens & _identifier_tokens(identifier)
    }
    if len(matches) == 1:
        return next(iter(matches))
    if sequence_count == 1 and len(originals) == 1:
        return next(iter(originals.values()))
    return ""


def validate(sequences, originals, *, organism=None, organism_source=None):
    checks = []

    all_dna = [s["sequence"] for s in sequences if s.get("sequence")]
    if not all_dna:
        return [make_check("no_sequences", False, "error", "No sequences to validate")]

    # 1. translation_fidelity
    if HAS_BIO:
        fidelity_issues = []
        no_original_count = 0
        for s in sequences:
            dna = s.get("sequence", "")
            if not dna or len(dna) % 3 != 0:
                fidelity_issues.append(f"{s['id']}(length not multiple of 3)")
                continue
            translated = str(Seq(dna).translate()).rstrip("*")
            orig = _matching_original(
                s["id"],
                originals,
                sequence_count=len(sequences),
            ) or s.get("original_sequence", "")
            if orig:
                # If original is DNA, translate it first
                if all(c in "ATGCatgc" for c in orig[:30]) and len(orig) > 50:
                    orig = str(Seq(orig).translate()).rstrip("*")
                orig = orig.rstrip("*")
                if translated != orig:
                    diff_pos = next((i for i, (a, b) in enumerate(zip(translated, orig)) if a != b), -1)
                    fidelity_issues.append(f"{s['id']}(mismatch at aa {diff_pos})")
            else:
                no_original_count += 1
        if no_original_count == len(sequences):
            checks.append(make_check(
                "translation_fidelity", True, "warning",
                "No original sequences provided (use --original for full fidelity check). "
                "Basic check: all sequences translate without errors.",
                value="no_original", threshold="100% aa match"))
        else:
            checks.append(make_check(
                "translation_fidelity", len(fidelity_issues) == 0, "error",
                "All translations match original protein" if not fidelity_issues
                else f"Translation mismatch: {fidelity_issues[:3]}",
                value=len(fidelity_issues), threshold="0 mismatches"))
    else:
        checks.append(make_check("translation_fidelity", True, "warning",
                                  "BioPython not available, skipping translation check"))

    # 2. gc_global
    gc_issues = []
    for s in sequences:
        gc = gc_content(s["sequence"])
        if gc < 0.30 or gc > 0.70:
            gc_issues.append(f"{s['id']}(GC={gc:.1%})")
    checks.append(make_check(
        "gc_global", len(gc_issues) == 0, "error",
        f"All sequences GC 30-70%" if not gc_issues
        else f"GC out of range: {gc_issues[:3]}",
        value=len(gc_issues), threshold="30-70%"))

    # 3. gc_window_100bp
    window_issues = 0
    for s in sequences:
        seq = s["sequence"].upper()
        for i in range(0, max(1, len(seq) - 99)):
            window = seq[i:i + 100]
            if len(window) < 50:
                continue
            wgc = gc_content(window)
            if wgc < 0.30 or wgc > 0.70:
                window_issues += 1
    checks.append(make_check(
        "gc_window_100bp", window_issues == 0, "warning",
        f"All 100bp windows within GC 30-70%" if window_issues == 0
        else f"{window_issues} windows outside GC 30-70% range",
        value=window_issues, threshold="0 violations"))

    # 4. bsai_eliminated
    bsai_patterns = ["GGTCTC", "GAGACC"]
    bsai_total = 0
    for s in sequences:
        bsai_total += len(find_sites(s["sequence"], bsai_patterns))
    checks.append(make_check(
        "bsai_eliminated", bsai_total == 0, "error",
        f"No BsaI sites (GGTCTC/GAGACC) found" if bsai_total == 0
        else f"{bsai_total} BsaI sites found",
        value=bsai_total, threshold="0 sites"))

    # 5. bbsi_bsmbi_eliminated
    other_patterns = ["GAAGAC", "GTCTTC", "CGTCTC", "GAGACG"]
    other_total = 0
    for s in sequences:
        other_total += len(find_sites(s["sequence"], other_patterns))
    checks.append(make_check(
        "bbsi_bsmbi_eliminated", other_total == 0, "error",
        f"No BbsI/BsmBI sites found" if other_total == 0
        else f"{other_total} BbsI/BsmBI sites found",
        value=other_total, threshold="0 sites"))

    # 6. cai_score: never evaluate one host with another host's table.
    cai_table = _ECOLI_W if organism == "e_coli" else None
    if cai_table is None or organism_source != "explicit_cli":
        check = make_check(
            "cai_score",
            False,
            "warning",
            "CAI not evaluated: the optimization artifact does not bind an "
            f"explicit supported host table (organism={organism or 'missing'}).",
            value="not_evaluated",
            threshold="host-specific verified CAI table",
        )
        check["evaluation_status"] = "not_evaluated"
        check["organism"] = organism
        checks.append(check)
    else:
        cai_issues = []
        cai_values = []
        for s in sequences:
            seq = s["sequence"].upper()
            if len(seq) < 3:
                continue
            codons = [seq[i:i + 3] for i in range(0, len(seq) - 2, 3)]
            if not codons:
                continue
            log_sum = 0.0
            count = 0
            for c in codons:
                w = cai_table.get(c)
                if w and w > 0:
                    log_sum += math.log(w)
                    count += 1
            cai = math.exp(log_sum / count) if count > 0 else 0.0
            cai_values.append((s["id"], round(cai, 3)))
            if cai < 0.70:
                cai_issues.append(f"{s['id']}(CAI={cai:.3f})")
        best_cai = max((v for _, v in cai_values), default=0)
        check = make_check(
            "cai_score", len(cai_issues) == 0, "warning",
            f"CAI = {best_cai:.3f}" + (" (good)" if best_cai >= 0.80 else " (acceptable)" if best_cai >= 0.70 else "")
            if not cai_issues else f"Low CAI: {cai_issues[:3]}",
            value=best_cai, threshold="> 0.70 (> 0.80 recommended)")
        check["evaluation_status"] = "evaluated"
        check["organism"] = organism
        checks.append(check)

    # 7. homopolymer_limit
    homo_issues = []
    for s in sequences:
        matches = re.findall(r"(A{6,}|T{6,}|G{6,}|C{6,})", s["sequence"].upper())
        if matches:
            homo_issues.append(f"{s['id']}({len(matches)} runs, max {max(len(m) for m in matches)}nt)")
    checks.append(make_check(
        "homopolymer_limit", len(homo_issues) == 0, "error",
        f"No homopolymer runs > 5nt" if not homo_issues
        else f"Homopolymer runs found: {homo_issues[:3]}",
        value=len(homo_issues), threshold="<= 5 consecutive"))

    # 8. length_consistent
    len_issues = []
    for s in sequences:
        orig_len = s.get("original_length", 0)
        opt_len = len(s.get("sequence", ""))
        orig_seq = _matching_original(
            s["id"],
            originals,
            sequence_count=len(sequences),
        ) or s.get("original_sequence", "")
        if orig_seq and all(c in "ATGCatgc" for c in orig_seq[:30]):
            orig_len = len(orig_seq)
        if orig_len > 0 and opt_len != orig_len:
            len_issues.append(f"{s['id']}({orig_len}→{opt_len})")
    checks.append(make_check(
        "length_consistent", len(len_issues) == 0, "error",
        f"All sequence lengths consistent" if not len_issues
        else f"Length mismatch: {len_issues[:3]}",
        value=len(len_issues), threshold="0 mismatches"))

    return checks


def main():
    parser = argparse.ArgumentParser(description="Validate codon optimization results")
    parser.add_argument("--input", required=True, help="Optimized sequences JSON or FASTA (absolute path)")
    parser.add_argument("--original", default="", help="Original sequences file for comparison")
    args = parser.parse_args()

    if not os.path.isfile(args.input):
        print(json.dumps({"status": "error", "error": f"File not found: {args.input}"}))
        sys.exit(1)

    try:
        sequences = load_sequences(args.input)
        originals = load_originals(args.original) if args.original else {}
        metadata = {}
        if os.path.splitext(args.input)[1].lower() == ".json":
            with open(args.input, encoding="utf-8") as handle:
                loaded = json.load(handle)
            metadata = loaded if isinstance(loaded, dict) else {}
    except Exception as e:
        print(json.dumps({"status": "error", "error": f"Failed to load: {e}"}))
        sys.exit(1)

    organism = str(metadata.get("organism") or "").strip() or None
    organism_source = str(metadata.get("organism_source") or "").strip() or None
    checks = validate(
        sequences,
        originals,
        organism=organism,
        organism_source=organism_source,
    )

    review_metadata = {}
    try:
        review_metadata = _review_metadata_projection(metadata, sequences)
    except ValueError as exc:
        checks.append(
            make_check(
                "review_lineage_binding",
                False,
                "error",
                str(exc),
                threshold="identity and optimized-sequence hashes must agree",
            )
        )

    fail_count = sum(1 for c in checks if not c["pass"] and c["severity"] == "error")
    warn_count = sum(1 for c in checks if not c["pass"] and c["severity"] == "warning")
    pass_count = sum(1 for c in checks if c["pass"])

    status = "fail" if fail_count > 0 else "warn" if warn_count > 0 else "pass"
    result = {
        "status": status,
        "summary": f"{pass_count}/{len(checks)} checks passed" +
                   (f", {fail_count} failed, {warn_count} warnings" if fail_count or warn_count else ""),
        "checks": checks,
        "organism": organism,
        "organism_source": organism_source,
        "pass_count": pass_count, "fail_count": fail_count, "warn_count": warn_count,
        "error": None,
    }
    if fail_count == 0:
        cai_check = next((check for check in checks if check.get("name") == "cai_score"), {})
        interaction_id = (
            "cai_plateau"
            if cai_check.get("evaluation_status") == "evaluated" and cai_check.get("pass") is False
            else "optimization_complete"
        )
        interaction, binding = _review_interaction(interaction_id)
        review_data = {
            "decision": "requires_review",
            "validation": {key: value for key, value in result.items() if key != "next_review"},
            "optimized_sequence_file": os.path.abspath(args.input),
            "review_contract_required": True,
            "review_contract_id": binding["contract_id"],
            "review_contract": binding,
            "interaction_contract": binding,
        }
        # Runtime integrity checks independently verify these bindings against
        # the approved upstream identity. The canonical validator also carries
        # the bounded, cross-checked source -> optimized lineage so the review
        # itself remains inspectable and hash-bound.
        review_data.update(review_metadata)
        result["next_review"] = {
            "tool": "request_expert_review",
            "review_type": interaction["review_type"],
            "summary": interaction["summary"],
            "reasoning": interaction["reasoning"],
            "data": review_data,
            "options": interaction["actions"],
            "review_contract_required": True,
            "review_contract_id": binding["contract_id"],
            "review_contract": binding,
        }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
