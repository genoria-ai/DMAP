#!/usr/bin/env python3
"""PCA primer design using Primerize (with fallback splitter).

Usage:
    python run_primerize.py --input "ATGAAA..." --min-tm 60 --max-length 60
    python run_primerize.py --input sequence.fasta --output-dir ./primers/

Output: JSON to stdout.
"""

import argparse
import copy
import contextlib
import csv
import hashlib
import io
import json
import os
import re
import sys
from typing import Any

try:
    from Bio import SeqIO
    from Bio.SeqUtils import MeltingTemp as mt
    HAS_BIOPYTHON = True
except ImportError:
    HAS_BIOPYTHON = False

def _stub_primerize_plotting_deps() -> None:
    """Stub matplotlib / xlwt so the vendored Primerize imports with numpy only.

    Primerize imports matplotlib + xlwt at module load for PLOTTING / Excel export,
    which `design()` (the only entry point we use) never calls. The sandbox has
    numpy but not those heavy libs, so we inject lightweight stubs — but only when
    the real modules are absent, so a genuine install still wins.
    """
    import types
    if "matplotlib" not in sys.modules:
        try:
            import matplotlib  # noqa: F401
        except Exception:
            mpl = types.ModuleType("matplotlib")
            mpl.__version__ = "3.5.0"
            mpl.use = lambda *a, **k: None
            plt = types.ModuleType("matplotlib.pyplot")
            mpl.pyplot = plt
            sys.modules["matplotlib"] = mpl
            sys.modules["matplotlib.pyplot"] = plt
    if "xlwt" not in sys.modules:
        try:
            import xlwt  # noqa: F401
        except Exception:
            sys.modules["xlwt"] = types.ModuleType("xlwt")


def _import_primerize_silent():
    """Import Primerize without letting dependency warnings corrupt JSON stdout."""
    _stub_primerize_plotting_deps()
    with contextlib.redirect_stdout(io.StringIO()):
        import primerize as _primerize  # type: ignore
    return _primerize


# Try to import primerize: installed → vendored source (skills/primerize-pca/vendor)
# → legacy tool dirs. The vendored RiboKit Primerize needs only numpy at runtime.
try:
    primerize = _import_primerize_silent()
    HAS_PRIMERIZE = True
except ImportError:
    HAS_PRIMERIZE = False
    _vendor_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "vendor")
    )
    for _p in [_vendor_dir, "/opt/tools", "/home/gem/tools", "/home/user/tools"]:
        if os.path.isdir(os.path.join(_p, "primerize")):
            sys.path.insert(0, _p)
            try:
                primerize = _import_primerize_silent()
                HAS_PRIMERIZE = True
                break
            except ImportError:
                sys.path.pop(0)


DNA_ALPHABET = set("ACGTN")


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", (value or "").strip()).strip("_").lower()
    return slug or "target_gene"


def _normalize_sequence(sequence: str) -> str:
    return re.sub(r"\s+", "", (sequence or "").upper())


def _is_existing_file(value: str) -> bool:
    try:
        return os.path.isfile(value)
    except OSError:
        return False


def _validate_sequence(sequence: str) -> list[str]:
    invalid = sorted(set(sequence) - DNA_ALPHABET)
    if invalid:
        return [f"Invalid DNA characters: {''.join(invalid)}"]
    if len(sequence) < 2:
        return ["Sequence is too short for PCA primer design"]
    return []


def _sequence_checksum(sequence: str) -> str:
    return "sha256:" + hashlib.sha256(sequence.encode("utf-8")).hexdigest()


def _file_checksum(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _normalize_checksum(value: object) -> str:
    digest = str(value or "").strip().lower()
    if digest.startswith("sha256:"):
        digest = digest.split(":", 1)[1]
    return digest


def _revcomp(sequence: str) -> str:
    table = str.maketrans("ACGTRYKMSWBDHVN", "TGCAYRMKSWVHDBN")
    return _normalize_sequence(sequence).translate(table)[::-1]


def _primer_direction(primer: dict[str, Any]) -> str:
    explicit = str(primer.get("direction") or "").strip().upper()
    if explicit in {"F", "FORWARD"}:
        return "F"
    if explicit in {"R", "REVERSE"}:
        return "R"
    name = str(primer.get("name") or "").strip().upper()
    match = re.search(r"(?:^|[-_])(\d+)([FR])$", name)
    return match.group(2) if match else ""


def _primer_set_checksum(primers: list[dict[str, Any]]) -> str:
    canonical = "".join(
        "\t".join(
            [
                str(index),
                str(primer.get("name") or ""),
                _primer_direction(primer),
                _normalize_sequence(primer.get("sequence") or ""),
            ]
        )
        + "\n"
        for index, primer in enumerate(primers, start=1)
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _largest_overlap(left: str, right: str, min_length: int = 1) -> int:
    for length in range(min(len(left), len(right)), min_length - 1, -1):
        if left[-length:] == right[:length]:
            return length
    return 0


def _adjacent_overlap_for_quality(
    left: str,
    right: str,
    min_length: int = 8,
) -> tuple[int, str]:
    """Return the strongest intended overlap orientation for adjacent oligos.

    This is a designer-side preflight only. ``validate_primers.py`` remains the
    independent authoritative validator and reruns the same hard thresholds on
    the persisted artifact.
    """

    candidates = [
        (_largest_overlap(left, right, min_length), "same_orientation"),
        (
            _largest_overlap(left, _revcomp(right), min_length),
            "target_reverse_complement",
        ),
        (
            _largest_overlap(_revcomp(left), right, min_length),
            "source_reverse_complement",
        ),
    ]
    length, orientation = max(candidates, key=lambda item: item[0])
    return length, orientation if length else "none"


def _trim_intended_overlap_for_quality(
    left: str,
    right: str,
    overlap: int,
    orientation: str,
) -> tuple[str, str]:
    if overlap <= 0:
        return left, right
    if orientation == "target_reverse_complement":
        return left[:-overlap], right[:-overlap]
    if orientation == "source_reverse_complement":
        return left[overlap:], right[overlap:]
    return left[:-overlap], right[overlap:]


def _max_complement_length(left: str, right: str) -> int:
    """Return the longest contiguous complement shared by two oligos."""

    reverse_right = _revcomp(right)
    best = 0
    for left_index in range(len(left)):
        for right_index in range(len(reverse_right)):
            length = 0
            while (
                left_index + length < len(left)
                and right_index + length < len(reverse_right)
                and left[left_index + length]
                == reverse_right[right_index + length]
            ):
                length += 1
            best = max(best, length)
    return best


def _hard_design_quality_risks(
    primers: list[dict[str, Any]],
    *,
    requested_min_length: int = 15,
    requested_max_length: int = 60,
) -> list[dict[str, Any]]:
    """Screen only hard, redesignable primer-quality risks.

    Identity, reconstruction, vector binding, and artifact integrity are
    handled by their existing fail-closed gates. This preflight is deliberately
    limited to sequence-layout risks that a different PCA split can improve:
    an oligo Tm below 55 C, an annealing length outside the requested design
    interval, or at least 12 bp of unintended contiguous complementarity.
    Warnings never trigger an automatic redesign.
    """

    risks: list[dict[str, Any]] = []
    tms = [float(primer.get("tm") or 0.0) for primer in primers]
    low_tm_indexes = [
        index
        for index, tm_value in enumerate(tms, start=1)
        if tm_value < 55.0
    ]
    if low_tm_indexes:
        risks.append(
            {
                "code": "tm_below_hard_floor",
                "threshold": ">=55C",
                "observed_min_tm_c": round(min(tms), 1),
                "primer_indexes": low_tm_indexes,
            }
        )

    annealing_lengths = [
        len(
            _normalize_sequence(
                primer.get("annealing_sequence") or primer.get("sequence") or ""
            )
        )
        for primer in primers
    ]
    nonconforming_length_indexes = [
        index
        for index, length in enumerate(annealing_lengths, start=1)
        if not requested_min_length <= length <= requested_max_length
    ]
    if nonconforming_length_indexes:
        risks.append(
            {
                "code": "requested_annealing_length_conflict",
                "threshold": (
                    f"{requested_min_length}-{requested_max_length}bp annealing"
                ),
                "observed_min_length_bp": min(annealing_lengths),
                "observed_max_length_bp": max(annealing_lengths),
                "primer_indexes": nonconforming_length_indexes,
            }
        )

    sequences = [
        _normalize_sequence(primer.get("sequence") or "")
        for primer in primers
    ]
    maximum_complement = 0
    worst_pair: list[int] = []
    for left_index in range(len(sequences)):
        for right_index in range(
            left_index + 1,
            min(len(sequences), left_index + 10),
        ):
            left = sequences[left_index]
            right = sequences[right_index]
            if right_index == left_index + 1:
                overlap, orientation = _adjacent_overlap_for_quality(left, right)
                left, right = _trim_intended_overlap_for_quality(
                    left,
                    right,
                    overlap,
                    orientation,
                )
            complement = (
                _max_complement_length(left, right)
                if left and right
                else 0
            )
            if complement > maximum_complement:
                maximum_complement = complement
                worst_pair = [left_index + 1, right_index + 1]
    if maximum_complement >= 12:
        risks.append(
            {
                "code": "unintended_complement_hard_risk",
                "threshold": "<12bp contiguous complement",
                "observed_max_complement_bp": maximum_complement,
                "primer_indexes": worst_pair,
            }
        )
    return risks


def _quality_attempt(
    *,
    attempt: int,
    engine: str,
    primers: list[dict[str, Any]],
    min_tm: float,
    min_length: int,
    max_length: int,
    reconstruction_status: str,
    reconstructed_sequence: str,
    expected_sequence: str,
    vector_homology_encoding: str,
) -> dict[str, Any]:
    risks = _hard_design_quality_risks(
        primers,
        requested_min_length=min_length,
        requested_max_length=max_length,
    )
    reconstructed = _normalize_sequence(reconstructed_sequence)
    expected = _normalize_sequence(expected_sequence)
    first_tail = (
        _normalize_sequence(primers[0].get("five_prime_tail") or "")
        if primers
        else ""
    )
    last_tail = (
        _normalize_sequence(primers[-1].get("five_prime_tail") or "")
        if primers
        else ""
    )
    vector_homology_required = vector_homology_encoding in {
        "terminal_tails",
        "target_encoded",
    }
    if vector_homology_encoding == "target_encoded":
        vector_tail_status = "target_encoded"
    elif vector_homology_required:
        vector_tail_status = (
            "terminal_tails_present"
            if first_tail
            and last_tail
            and _primer_direction(primers[0]) == "F"
            and _primer_direction(primers[-1]) == "R"
            else "terminal_tails_missing"
        )
    else:
        vector_tail_status = "not_required"
    annealing_lengths = [
        len(
            _normalize_sequence(
                primer.get("annealing_sequence") or primer.get("sequence") or ""
            )
        )
        for primer in primers
    ]
    nonconforming_length_indexes = [
        index
        for index, length in enumerate(annealing_lengths, start=1)
        if not min_length <= length <= max_length
    ]
    return {
        "attempt": attempt,
        "engine": engine,
        "parameters": {
            "min_tm_c": float(min_tm),
            "min_length_bp": int(min_length),
            "max_length_bp": int(max_length),
        },
        "primer_count": len(primers),
        "primer_set_sha256": _primer_set_checksum(primers),
        "reconstruction_status": reconstruction_status,
        "reconstructed_target": {
            "status": reconstruction_status,
            "length": len(reconstructed),
            "sha256": _sequence_checksum(reconstructed) if reconstructed else "",
            "expected_length": len(expected),
            "expected_sha256": _sequence_checksum(expected) if expected else "",
            "matches_expected": bool(
                reconstruction_status == "verified"
                and reconstructed
                and reconstructed == expected
            ),
        },
        "vector_homology": {
            "required": vector_homology_required,
            "encoding_mode": vector_homology_encoding,
            "terminal_tail_status": vector_tail_status,
            "first_tail_sha256": (
                _sequence_checksum(first_tail) if first_tail else ""
            ),
            "last_tail_sha256": (
                _sequence_checksum(last_tail) if last_tail else ""
            ),
            "junction_binding_status": (
                "pending_attempt_selection"
                if vector_homology_encoding == "target_encoded"
                or (
                    vector_homology_required
                    and vector_tail_status == "terminal_tails_present"
                )
                else "not_required"
                if not vector_homology_required
                else "unavailable"
            ),
        },
        "annealing_length_conformance": {
            "status": "verified" if not nonconforming_length_indexes else "conflict",
            "requested_min_bp": int(min_length),
            "requested_max_bp": int(max_length),
            "observed_min_bp": min(annealing_lengths) if annealing_lengths else 0,
            "observed_max_bp": max(annealing_lengths) if annealing_lengths else 0,
            "nonconforming_primer_indexes": nonconforming_length_indexes,
        },
        "hard_quality_risk_count": len(risks),
        "hard_quality_risks": risks,
        "selected": False,
    }


def _quality_recovery_is_improvement(
    primary: dict[str, Any],
    recovery: dict[str, Any],
    *,
    recovery_error: str = "",
) -> bool:
    """Select a recovery only when it removes every preflight hard risk."""

    if recovery_error:
        return False
    return (
        int(primary.get("hard_quality_risk_count") or 0) > 0
        and int(recovery.get("hard_quality_risk_count") or 0) == 0
        and (recovery.get("reconstructed_target") or {}).get(
            "matches_expected"
        )
        is True
        and (recovery.get("annealing_length_conformance") or {}).get("status")
        == "verified"
    )


def _annotate_target_coordinates(
    primers: list[dict[str, Any]], target_sequence: str
) -> None:
    """Attach adjacent target coordinates when an ordered design maps exactly."""

    target = _normalize_sequence(target_sequence)
    previous_start = 0
    covered_end = 0
    for index, primer in enumerate(primers):
        direction = _primer_direction(primer)
        if not direction:
            direction = "F" if index % 2 == 0 else "R"
        primer["direction"] = direction
        sequence = _normalize_sequence(primer.get("sequence") or "")
        oriented = sequence if direction == "F" else _revcomp(sequence)
        starts = [
            match.start()
            for match in re.finditer(f"(?={re.escape(oriented)})", target)
        ]
        if index == 0 and 0 in starts:
            start = 0
        else:
            plausible = [
                item
                for item in starts
                if item >= previous_start and item <= covered_end
            ]
            if not plausible:
                return
            start = min(plausible)
        end = start + len(oriented)
        primer["target_start"] = start
        primer["target_end"] = end
        previous_start = start
        covered_end = max(covered_end, end)


def reconstruct_primer_target(
    primers: list[dict[str, Any]], expected_length: int = 0
) -> dict[str, Any]:
    """Reconstruct the target from ordered F/R oligos.

    Explicit target coordinates are preferred.  Legacy designs can still be
    checked by orienting each oligo and joining adjacent overlaps.
    """

    if not primers:
        return {"status": "conflict", "reason": "no_primers", "sequence": ""}
    directions = [_primer_direction(primer) for primer in primers]
    if any(not direction for direction in directions):
        return {
            "status": "insufficient",
            "reason": "primer_direction_missing",
            "sequence": "",
        }
    oriented = [
        _normalize_sequence(
            primer.get("annealing_sequence") or primer.get("sequence") or ""
        )
        if direction == "F"
        else _revcomp(
            primer.get("annealing_sequence") or primer.get("sequence") or ""
        )
        for primer, direction in zip(primers, directions, strict=True)
    ]

    has_coordinates = all(
        isinstance(primer.get("target_start"), int)
        and isinstance(primer.get("target_end"), int)
        for primer in primers
    )
    if has_coordinates:
        canvas_length = expected_length or max(
            int(primer["target_end"]) for primer in primers
        )
        canvas: list[str | None] = [None] * canvas_length
        for primer, segment in zip(primers, oriented, strict=True):
            start = int(primer["target_start"])
            end = int(primer["target_end"])
            if start < 0 or end > canvas_length or end - start != len(segment):
                return {
                    "status": "conflict",
                    "reason": "primer_coordinate_length_conflict",
                    "sequence": "",
                }
            for offset, base in enumerate(segment, start=start):
                if canvas[offset] not in (None, base):
                    return {
                        "status": "conflict",
                        "reason": f"primer_base_conflict_at_{offset}",
                        "sequence": "",
                    }
                canvas[offset] = base
        if any(base is None for base in canvas):
            return {
                "status": "conflict",
                "reason": "primer_coverage_gap",
                "sequence": "",
            }
        reconstructed = "".join(str(base) for base in canvas)
    else:
        reconstructed = oriented[0]
        for segment in oriented[1:]:
            overlap = _largest_overlap(reconstructed, segment, min_length=8)
            if not overlap:
                return {
                    "status": "conflict",
                    "reason": "adjacent_oriented_oligos_do_not_overlap",
                    "sequence": "",
                }
            reconstructed += segment[overlap:]

    if expected_length and len(reconstructed) != expected_length:
        return {
            "status": "conflict",
            "reason": (
                f"reconstructed_length_{len(reconstructed)}_does_not_match_"
                f"expected_{expected_length}"
            ),
            "sequence": reconstructed,
        }
    return {
        "status": "verified",
        "reason": "ordered_oligos_reconstruct_target",
        "sequence": reconstructed,
    }


def _safe_load_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _input_slug_from_path(input_val: str) -> str:
    if not _is_existing_file(input_val):
        return "target_gene"
    stem = os.path.splitext(os.path.basename(input_val))[0]
    stem = re.sub(
        r"(_optimized(?:_v\d+)?|_reference|_sequence(?:_identity|_candidates|_review_payload)?|_ncbi_.*|_split_.*|_primer.*)$",
        "",
        stem,
        flags=re.IGNORECASE,
    )
    return _slugify(stem)


def _artifact_output_slug(input_slug: str, gene_slug: str) -> str:
    """Choose the per-identity filename namespace for generated artifacts.

    Modern gene-assembly Todos pass an instance-scoped
    ``{sequence_output_slug}_optimized.fasta``.  The biological ``gene_slug``
    is intentionally target-level (for example ``gfp``), so using it for the
    output filename would make two selected GFP records overwrite one another
    and would disagree with the execution contract consumed by the validator.
    Preserve the target-level slug for metadata, but use the input-derived
    instance slug when it is the target slug plus a workflow suffix.  Legacy
    callers with an unrelated/upload filename retain the historical target
    filename namespace.
    """

    candidate = _slugify(str(input_slug or ""))
    target = _slugify(str(gene_slug or ""))
    if not candidate or candidate == "target_gene":
        return target or candidate or "target_gene"
    if candidate == target or (target and candidate.startswith(target + "_")):
        return candidate
    return target or candidate


def _identity_candidate_paths(input_val: str, input_slug: str) -> list[str]:
    search_dir = os.getcwd()
    if _is_existing_file(input_val):
        search_dir = os.path.dirname(os.path.abspath(input_val)) or os.getcwd()
    paths = [
        os.path.join(search_dir, f"{input_slug}_sequence_identity_approved.json"),
        os.path.join(search_dir, f"{input_slug}_sequence_identity.json"),
        os.path.join(search_dir, "sequence_identity_approved.json"),
        os.path.join(search_dir, "sequence_identity.json"),
    ]
    # Never bind an input to the first unrelated ``*_sequence_identity.json``
    # that happens to share its directory.  Only the input-derived name and the
    # deliberate generic alias are safe implicit candidates.
    return list(dict.fromkeys(paths))


def _identity_metadata_for_input(input_val: str, input_slug: str) -> dict[str, Any]:
    for path in _identity_candidate_paths(input_val, input_slug):
        if os.path.isfile(path):
            data = _safe_load_json(path)
            if data:
                return data
    return {}


def _collect_preferred_record_ids(identity: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for key in (
        "source_accession",
        "selected_accession",
        "accession",
        "selected_record_id",
        "sequence_accession",
    ):
        value = identity.get(key)
        if isinstance(value, str) and value.strip():
            values.append(value.strip())

    selected_candidate = identity.get("selected_candidate_id")
    if isinstance(selected_candidate, str) and selected_candidate.strip():
        values.append(selected_candidate.rsplit(":", 1)[-1].strip())

    source = identity.get("source")
    if isinstance(source, dict):
        for key in ("accession_version", "accession"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                values.append(value.strip())

    return list(dict.fromkeys(values))


def _find_upstream_metadata(
    input_val: str,
    gene_slug: str,
    input_slug: str,
) -> dict:
    """Collect nearby identity/optimization metadata without making it mandatory."""
    search_dir = os.getcwd()
    input_stem = ""
    if _is_existing_file(input_val):
        search_dir = os.path.dirname(os.path.abspath(input_val)) or os.getcwd()
        input_stem = os.path.splitext(os.path.basename(input_val))[0]

    slugs = list(dict.fromkeys(item for item in (input_slug, gene_slug) if item))
    identity_paths = [
        os.path.join(search_dir, f"{slug}_sequence_identity_approved.json")
        for slug in slugs
    ] + [
        os.path.join(search_dir, f"{slug}_sequence_identity.json")
        for slug in slugs
    ]
    optimization_paths: list[str] = []
    if input_stem:
        optimization_paths.append(os.path.join(search_dir, f"{input_stem}.json"))
    for slug in slugs:
        optimization_paths.extend(
            [
                os.path.join(search_dir, f"{slug}_optimization_report.json"),
                os.path.join(search_dir, f"{slug}_optimized.json"),
            ]
        )

    candidates = {
        "sequence_identity": [
            *identity_paths,
            os.path.join(search_dir, "sequence_identity_approved.json"),
            os.path.join(search_dir, "sequence_identity.json"),
        ],
        "sequence_identity_approval": [
            *[
                os.path.join(
                    search_dir,
                    f"{slug}_sequence_identity_approval_receipt.json",
                )
                for slug in slugs
            ],
            os.path.join(
                search_dir,
                "sequence_identity_approval_receipt.json",
            ),
        ],
        "optimization_report": [
            *optimization_paths,
            os.path.join(search_dir, "optimization_report.json"),
        ],
    }

    metadata = {}
    for key, paths in candidates.items():
        for path in paths:
            if os.path.isfile(path):
                metadata[key] = {
                    "path": path,
                    "sha256": _file_checksum(path),
                    "data": _safe_load_json(path),
                }
                break
    return metadata


def _optimization_output_facts(data: dict[str, Any]) -> tuple[int | None, str]:
    if data.get("schema_version") == "dnachisel_optimization.v2":
        lineage_record, result_record = _single_optimization_output(data)
        digest = _normalize_checksum(lineage_record.get("output_sequence_sha256"))
        length_value = result_record.get("optimized_length")
        try:
            length = int(length_value) if length_value not in (None, "") else None
        except (TypeError, ValueError):
            length = None
        return length, digest
    records: list[dict[str, Any]] = []
    for key in ("sequence_lineage", "results", "results_brief"):
        value = data.get(key)
        if isinstance(value, list):
            records.extend(item for item in value if isinstance(item, dict))
    for record in records:
        digest = _normalize_checksum(record.get("output_sequence_sha256"))
        length_value = record.get("optimized_length")
        try:
            length = int(length_value) if length_value not in (None, "") else None
        except (TypeError, ValueError):
            length = None
        if digest or length is not None:
            return length, digest
    return None, ""


def _single_optimization_output(
    data: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the only successful DNAChisel lineage/result pair."""

    if data.get("schema_version") != "dnachisel_optimization.v2":
        raise ValueError("optimization_provenance_requires_dnachisel_v2")
    lineage = data.get("sequence_lineage")
    results = data.get("results")
    lineage_records = (
        [item for item in lineage if isinstance(item, dict)]
        if isinstance(lineage, list)
        else []
    )
    result_records = (
        [item for item in results if isinstance(item, dict)]
        if isinstance(results, list)
        else []
    )
    if len(lineage_records) != 1 or len(result_records) != 1:
        raise ValueError("optimization_output_must_be_single_record")
    for field, expected in (
        ("total_sequences", 1),
        ("optimized_count", 1),
        ("failed_count", 0),
    ):
        value = data.get(field)
        if value not in (None, ""):
            try:
                observed = int(value)
            except (TypeError, ValueError):
                raise ValueError(f"optimization_{field}_invalid") from None
            if observed != expected:
                raise ValueError(f"optimization_{field}_conflict")
    lineage_record = lineage_records[0]
    result = result_records[0]
    if result.get("constraints_passed") is not True:
        raise ValueError("optimization_result_constraints_not_passed")
    optimized = _normalize_sequence(str(result.get("optimized_sequence") or ""))
    if not optimized:
        raise ValueError("optimization_result_sequence_missing")
    observed_hash = _normalize_checksum(_sequence_checksum(optimized))
    lineage_hash = _normalize_checksum(lineage_record.get("output_sequence_sha256"))
    result_hash = _normalize_checksum(result.get("output_sequence_sha256"))
    if not lineage_hash or lineage_hash != observed_hash or result_hash != observed_hash:
        raise ValueError("optimization_output_sequence_sha256_conflict")
    for field in ("source_sequence_sha256", "input_sequence_sha256"):
        lineage_value = _normalize_checksum(lineage_record.get(field))
        result_value = _normalize_checksum(result.get(field))
        if not lineage_value or not result_value or lineage_value != result_value:
            raise ValueError(f"optimization_{field}_lineage_conflict")
    return lineage_record, result


def _resolve_receipt_ref(identity_path: str, pointer: object, role: str) -> str:
    root = os.path.realpath(os.path.dirname(os.path.abspath(identity_path)) or ".")
    declared = (
        str(pointer.get("path") or "").strip()
        if isinstance(pointer, dict)
        else str(pointer or "").strip()
    )
    if not declared:
        raise ValueError(f"approval_receipt_{role}_path_missing")
    candidate = declared if os.path.isabs(declared) else os.path.join(root, declared)
    resolved = os.path.realpath(os.path.abspath(candidate))
    try:
        in_workspace = os.path.commonpath([root, resolved]) == root
    except ValueError:
        in_workspace = False
    if not in_workspace:
        raise ValueError(f"approval_receipt_{role}_path_escape")
    if not os.path.isfile(resolved):
        raise ValueError(f"approval_receipt_{role}_file_missing")
    return resolved


def _verify_identity_approval_receipt(
    identity_meta: dict[str, Any],
    approval_meta: dict[str, Any],
) -> dict[str, Any]:
    identity = identity_meta.get("data")
    identity = identity if isinstance(identity, dict) else {}
    if identity.get("schema_version") != "sequence_identity.v3":
        return {}
    status = str(identity.get("selection_status") or "pending").lower()
    if status == "not_required":
        return {"status": "not_required"}
    if status != "approved":
        return {}
    identity_path = os.path.realpath(str(identity_meta.get("path") or ""))
    suffix = "_sequence_identity_approved.json"
    if not identity_path.endswith(suffix):
        raise ValueError("approved_identity_filename_invalid")
    approval_path = str(approval_meta.get("path") or "")
    expected_receipt = identity_path[: -len(suffix)] + (
        "_sequence_identity_approval_receipt.json"
    )
    if not approval_path or os.path.realpath(approval_path) != expected_receipt:
        raise ValueError("sequence_identity_approval_receipt_missing")
    receipt = _strict_load_json(expected_receipt)
    if (
        receipt.get("schema_version") != "sequence_identity_approval_receipt.v1"
        or receipt.get("review_type") != "sequence_selection"
        or receipt.get("decision") != "approved"
    ):
        raise ValueError("sequence_identity_approval_receipt_invalid")
    approved_ref = receipt.get("approved_identity")
    source_ref = receipt.get("source_identity")
    approved_path = _resolve_receipt_ref(identity_path, approved_ref, "approved")
    source_path = _resolve_receipt_ref(identity_path, source_ref, "source")
    if approved_path != identity_path:
        raise ValueError("approval_receipt_approved_identity_path_conflict")
    expected_source_name = os.path.basename(identity_path).replace(
        suffix, "_sequence_identity.json"
    )
    if os.path.basename(source_path) != expected_source_name:
        raise ValueError("approval_receipt_source_identity_path_conflict")
    for role, ref, path in (
        ("approved", approved_ref, approved_path),
        ("source", source_ref, source_path),
    ):
        declared = _normalize_checksum(
            ref.get("sha256") if isinstance(ref, dict) else None
        )
        if not re.fullmatch(r"[0-9a-f]{64}", declared):
            raise ValueError(f"approval_receipt_{role}_sha256_invalid")
        if declared != _normalize_checksum(_file_checksum(path)):
            raise ValueError(f"approval_receipt_{role}_sha256_conflict")
    source = _strict_load_json(source_path)
    selected = identity.get("selected_sequence")
    selected = selected if isinstance(selected, dict) else {}
    source_selected = source.get("selected_sequence")
    source_selected = source_selected if isinstance(source_selected, dict) else {}
    selected_hash = _normalize_checksum(selected.get("sha256"))
    if (
        source.get("selection_status") != "pending"
        or _normalize_checksum(source_selected.get("sha256")) != selected_hash
        or _normalize_checksum(receipt.get("selected_sequence_sha256"))
        != selected_hash
    ):
        raise ValueError("approval_receipt_selected_sequence_conflict")
    requested_target = str(identity.get("requested_target") or "")
    if (
        not requested_target
        or str(source.get("requested_target") or "") != requested_target
        or str(receipt.get("requested_target") or "") != requested_target
    ):
        raise ValueError("approval_receipt_requested_target_conflict")
    identity_source = identity.get("source")
    identity_source = identity_source if isinstance(identity_source, dict) else {}
    pending_source = source.get("source")
    pending_source = pending_source if isinstance(pending_source, dict) else {}
    accession = str(
        identity_source.get("accession_version")
        or identity_source.get("accession")
        or ""
    )
    pending_accession = str(
        pending_source.get("accession_version") or pending_source.get("accession") or ""
    )
    if not accession or pending_accession != accession or str(
        receipt.get("source_accession") or ""
    ) != accession:
        raise ValueError("approval_receipt_source_accession_conflict")
    return {
        "status": "verified",
        "path": expected_receipt,
        "sha256": _file_checksum(expected_receipt),
    }


def _v3_identity_gate(
    identity: dict[str, Any], *, allow_protein_derivation: bool
) -> tuple[str, str, str]:
    """Validate approval and return ``(kind, role, selected_sha256)``."""

    if identity.get("schema_version") != "sequence_identity.v3":
        return "", "", ""
    selected = identity.get("selected_sequence")
    selected = selected if isinstance(selected, dict) else {}
    status = str(identity.get("selection_status") or "pending").lower()
    if status not in {"approved", "not_required"}:
        raise ValueError(f"identity_selection_not_approved:{status or 'missing'}")
    kind = str(selected.get("kind") or "").lower()
    role = str(selected.get("role") or "").lower()
    selected_hash = _normalize_checksum(selected.get("sha256"))
    if not selected_hash:
        raise ValueError("identity_selected_sequence_sha256_missing")
    if kind == "protein" or role == "protein":
        if kind != "protein" or role != "protein":
            raise ValueError("identity_kind_role_conflict:protein")
        if not allow_protein_derivation:
            raise ValueError("protein_identity_requires_verified_dna_optimization")
    elif kind == "dna" and role in {"cds", "optimized_sequence", "user_provided"}:
        if identity.get("requires_sequence_confirmation") is True:
            raise ValueError("identity_dna_sequence_confirmation_still_required")
    else:
        raise ValueError(f"identity_not_dna_design_compatible:{kind}:{role}")
    return kind, role, selected_hash


def _required_positive_int(value: object, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"protein_to_dna_derivation_{field}_invalid")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"protein_to_dna_derivation_{field}_invalid") from None
    if parsed <= 0:
        raise ValueError(f"protein_to_dna_derivation_{field}_invalid")
    return parsed


def _verify_protein_to_dna_derivation(
    *,
    data: dict[str, Any],
    identity: dict[str, Any],
    record: dict[str, Any],
    result: dict[str, Any],
    identity_kind: str,
    selected_hash: str,
) -> dict[str, Any] | None:
    """Require the exact protein-hash-bound reverse-translation artifact."""

    source_kind = str(record.get("source_sequence_kind") or "").lower()
    result_source_kind = str(result.get("source_sequence_kind") or "").lower()
    lineage_derivation = record.get("protein_to_dna_derivation")
    result_derivation = result.get("protein_to_dna_derivation")

    if identity_kind != "protein":
        if source_kind == "protein" or result_source_kind == "protein":
            raise ValueError("optimization_source_kind_conflict:unexpected_protein")
        if lineage_derivation not in (None, {}) or result_derivation not in (None, {}):
            raise ValueError("dna_identity_must_not_claim_protein_to_dna_derivation")
        return None

    if source_kind != "protein" or result_source_kind != "protein":
        raise ValueError("protein_identity_requires_protein_optimization_lineage")
    if not isinstance(lineage_derivation, dict) or not lineage_derivation:
        raise ValueError("protein_identity_requires_verified_dna_optimization")
    if not isinstance(result_derivation, dict) or not result_derivation:
        raise ValueError("protein_identity_requires_verified_dna_optimization")
    if lineage_derivation != result_derivation:
        raise ValueError("protein_to_dna_derivation_result_lineage_conflict")
    if lineage_derivation.get("schema_version") != "protein_to_dna_derivation.v1":
        raise ValueError("protein_to_dna_derivation_schema_invalid")
    if lineage_derivation.get("kind") != "reverse_translation":
        raise ValueError("protein_to_dna_derivation_kind_invalid")
    if (
        lineage_derivation.get("method")
        != "standard_codon_table_first_codon.v1"
    ):
        raise ValueError("protein_to_dna_derivation_method_invalid")

    organism = str(data.get("organism") or "")
    if not organism or str(lineage_derivation.get("organism") or "") != organism:
        raise ValueError("protein_to_dna_derivation_organism_conflict")

    source_hash = _normalize_checksum(
        lineage_derivation.get("source_protein_sha256")
    )
    derived_hash = _normalize_checksum(lineage_derivation.get("derived_dna_sha256"))
    if not re.fullmatch(r"[0-9a-f]{64}", source_hash):
        raise ValueError("protein_to_dna_derivation_source_hash_invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", derived_hash):
        raise ValueError("protein_to_dna_derivation_derived_hash_invalid")
    if source_hash != selected_hash:
        raise ValueError("protein_to_dna_derivation_approved_protein_hash_conflict")
    if source_hash != _normalize_checksum(record.get("source_sequence_sha256")):
        raise ValueError("protein_to_dna_derivation_lineage_source_hash_conflict")
    if source_hash != _normalize_checksum(result.get("source_sequence_sha256")):
        raise ValueError("protein_to_dna_derivation_result_source_hash_conflict")
    if derived_hash != _normalize_checksum(record.get("input_sequence_sha256")):
        raise ValueError("protein_to_dna_derivation_lineage_input_hash_conflict")
    if derived_hash != _normalize_checksum(result.get("input_sequence_sha256")):
        raise ValueError("protein_to_dna_derivation_result_input_hash_conflict")

    selected = identity.get("selected_sequence")
    selected = selected if isinstance(selected, dict) else {}
    source_length = _required_positive_int(
        lineage_derivation.get("source_protein_length"),
        "source_protein_length",
    )
    identity_length = _required_positive_int(
        selected.get("length"),
        "identity_source_protein_length",
    )
    result_source_length = _required_positive_int(
        result.get("source_sequence_length"),
        "result_source_sequence_length",
    )
    derived_length = _required_positive_int(
        lineage_derivation.get("derived_dna_length"),
        "derived_dna_length",
    )
    result_input_length = _required_positive_int(
        result.get("original_length"),
        "result_original_length",
    )
    if source_length != identity_length or source_length != result_source_length:
        raise ValueError("protein_to_dna_derivation_source_length_conflict")
    if derived_length != result_input_length or derived_length != source_length * 3:
        raise ValueError("protein_to_dna_derivation_derived_length_conflict")
    return dict(lineage_derivation)


def _verify_optimization_identity_lineage(
    *,
    data: dict[str, Any],
    identity: dict[str, Any],
    identity_path: str,
    observed_output_hash: str,
) -> dict[str, Any]:
    """Verify one exact optimization output back to the approved identity."""

    kind, _, selected_hash = _v3_identity_gate(
        identity, allow_protein_derivation=True
    )
    if not selected_hash:  # legacy identity: no strict lineage contract available
        return {"status": "legacy", "warnings": ["v3 identity lineage unavailable"]}

    record, result = _single_optimization_output(data)
    if _normalize_checksum(record.get("output_sequence_sha256")) != observed_output_hash:
        raise ValueError("optimization_output_lineage_missing")
    if _normalize_checksum(result.get("output_sequence_sha256")) != observed_output_hash:
        raise ValueError("optimization_result_output_missing")
    source_hash = _normalize_checksum(record.get("source_sequence_sha256"))
    lineage_identity_hash = _normalize_checksum(
        record.get("identity_selected_sequence_sha256")
    )
    if source_hash != selected_hash:
        raise ValueError(
            f"optimization_source_identity_conflict:expected_{selected_hash}:observed_{source_hash}"
        )
    if lineage_identity_hash and lineage_identity_hash != selected_hash:
        raise ValueError("optimization_declared_identity_sha256_conflict")
    source_kind = str(record.get("source_sequence_kind") or "").lower()
    if source_kind and source_kind != kind:
        raise ValueError(
            f"optimization_source_kind_conflict:expected_{kind}:observed_{source_kind}"
        )

    binding = data.get("identity_binding")
    binding = binding if isinstance(binding, dict) else {}
    if _normalize_checksum(binding.get("selected_sequence_sha256")) != selected_hash:
        raise ValueError("optimization_identity_binding_sequence_conflict")
    declared_artifact_hash = _normalize_checksum(
        binding.get("identity_artifact_sha256")
    )
    actual_artifact_hash = _normalize_checksum(_file_checksum(identity_path))
    if not declared_artifact_hash or declared_artifact_hash != actual_artifact_hash:
        raise ValueError("optimization_identity_artifact_hash_conflict")
    protein_derivation = _verify_protein_to_dna_derivation(
        data=data,
        identity=identity,
        record=record,
        result=result,
        identity_kind=kind,
        selected_hash=selected_hash,
    )
    return {
        "status": "verified",
        "source_sequence_kind": kind,
        "identity_artifact_sha256": f"sha256:{actual_artifact_hash}",
        "selected_sequence_sha256": f"sha256:{selected_hash}",
        "protein_to_dna_derivation": protein_derivation,
    }


def _identity_sequence_facts(identity: dict[str, Any]) -> tuple[int | None, str, str]:
    selected = identity.get("selected_sequence")
    selected = selected if isinstance(selected, dict) else {}
    source = identity.get("source")
    source = source if isinstance(source, dict) else {}
    length_value = selected.get("length")
    if length_value in (None, ""):
        length_value = identity.get("sequence_length")
    try:
        length = int(length_value) if length_value not in (None, "") else None
    except (TypeError, ValueError):
        raise ValueError(f"identity_invalid_sequence_length:{length_value}") from None
    digest = _normalize_checksum(
        selected.get("sha256")
        or identity.get("sequence_sha256")
        or identity.get("sequence_checksum")
    )
    role = str(selected.get("role") or "").lower()
    record_role = str(source.get("record_role") or identity.get("record_role") or "").lower()
    if role == "whole_record" or (record_role == "whole_record" and role != "cds"):
        raise ValueError("whole_record_requires_cds_extraction_before_primer_design")
    return length, digest, role


def _validate_input_binding(
    sequence: str,
    identity: dict[str, Any],
    upstream_metadata: dict[str, Any],
) -> dict[str, Any]:
    observed_length = len(sequence)
    observed_hash = _normalize_checksum(_sequence_checksum(sequence))
    warnings: list[str] = []

    optimization = upstream_metadata.get("optimization_report")
    optimization = optimization if isinstance(optimization, dict) else {}
    optimization_data = optimization.get("data")
    optimization_data = optimization_data if isinstance(optimization_data, dict) else {}
    identity_meta = upstream_metadata.get("sequence_identity")
    identity_meta = identity_meta if isinstance(identity_meta, dict) else {}
    identity_path = str(identity_meta.get("path") or "")
    approval_meta = upstream_metadata.get("sequence_identity_approval")
    approval_meta = approval_meta if isinstance(approval_meta, dict) else {}
    lineage_binding: dict[str, Any] = {}
    approval_binding: dict[str, Any] = {}
    if identity and not optimization_data:
        selected = identity.get("selected_sequence")
        selected = selected if isinstance(selected, dict) else {}
        if (
            str(selected.get("kind") or "").lower() == "protein"
            or str(selected.get("role") or "").lower() == "protein"
        ):
            _v3_identity_gate(identity, allow_protein_derivation=False)
    if optimization_data:
        optimization_path = str(optimization.get("path") or "")
        declared_report_hash = _normalize_checksum(optimization.get("sha256"))
        if not optimization_path or not os.path.isfile(optimization_path):
            raise ValueError("optimization_report_artifact_missing")
        actual_report_hash = _normalize_checksum(_file_checksum(optimization_path))
        if (
            not declared_report_hash
            or declared_report_hash != actual_report_hash
            or _strict_load_json(optimization_path) != optimization_data
        ):
            raise ValueError("optimization_report_artifact_hash_conflict")
        expected_length, expected_hash = _optimization_output_facts(optimization_data)
    else:
        expected_length, expected_hash = None, ""
    if expected_length is not None or expected_hash:
        source = optimization.get("path") or "optimization_report"
    else:
        expected_length, expected_hash, _ = _identity_sequence_facts(identity) if identity else (None, "", "")
        source = "sequence_identity" if identity else "input_only"

    conflicts: list[str] = []
    if expected_length is not None and expected_length != observed_length:
        conflicts.append(
            f"length_mismatch:expected_{expected_length}:observed_{observed_length}"
        )
    if expected_hash and expected_hash != observed_hash:
        conflicts.append(
            f"sha256_mismatch:expected_{expected_hash}:observed_{observed_hash}"
        )
    if conflicts:
        raise ValueError("input_sequence_identity_conflict:" + ";".join(conflicts))

    if identity:
        approval_binding = _verify_identity_approval_receipt(
            identity_meta,
            approval_meta,
        )
        if optimization_data and expected_hash:
            lineage_binding = _verify_optimization_identity_lineage(
                data=optimization_data,
                identity=identity,
                identity_path=identity_path,
                observed_output_hash=observed_hash,
            )
        else:
            _v3_identity_gate(identity, allow_protein_derivation=False)

    if expected_hash:
        status = "verified"
    else:
        status = "inferred"
        warnings.append("upstream_sequence_hash_missing; inferred from actual primer input")
    return {
        "status": status,
        "source": source,
        "length": observed_length,
        "sha256": f"sha256:{observed_hash}",
        "optimization_identity_lineage": lineage_binding or None,
        "sequence_identity_approval": approval_binding or None,
        "warnings": warnings,
    }


def _strict_load_json(path: str) -> dict[str, Any]:
    def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for key, value in pairs:
            if key in payload:
                raise ValueError(f"duplicate_json_key:{key}")
            payload[key] = value
        return payload

    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle, object_pairs_hook=reject_duplicate_keys)
    if not isinstance(payload, dict):
        raise ValueError("vector_design_must_be_json_object")
    return payload


def _validated_vector_design(
    path: str,
    *,
    core_sequence: str,
) -> dict[str, Any]:
    """Verify one exact vector design and return its explicit encoding mode."""

    if not path or not os.path.isfile(path):
        raise ValueError("vector_design_path_missing")
    design = _strict_load_json(path)
    design_schema = str(design.get("schema_version") or "")
    if design_schema not in {
        "vector_assembly_design.v3",
        "vector_assembly_design.v4",
    }:
        raise ValueError("vector_design_schema_invalid")
    if design.get("status") != "success":
        raise ValueError(
            "vector_design_not_ready:" + str(design.get("status") or "missing")
        )
    if (design.get("execution_readiness") or {}).get("status") != "ready":
        raise ValueError("vector_design_execution_readiness_blocked")
    candidate = design.get("junction_candidate")
    expected_candidate_schema = (
        "vector_homology_junction_candidate.v2"
        if design_schema == "vector_assembly_design.v4"
        else "vector_homology_junction_candidate.v1"
    )
    if (
        not isinstance(candidate, dict)
        or candidate.get("schema_version") != expected_candidate_schema
    ):
        raise ValueError("vector_junction_candidate_missing")

    insert = candidate.get("insert")
    vector = candidate.get("vector")
    linearization = candidate.get("linearization")
    arms = candidate.get("homology_arms")
    selection = candidate.get("selection")
    if not all(
        isinstance(value, dict)
        for value in (insert, vector, linearization, arms, selection)
    ):
        raise ValueError("vector_design_required_sections_missing")
    core_hash = _sequence_checksum(core_sequence)
    if (
        int(insert.get("length_bp") or 0) != len(core_sequence)
        or _normalize_checksum(insert.get("sequence_sha256"))
        != _normalize_checksum(core_hash)
    ):
        raise ValueError("vector_design_insert_identity_conflict")

    vector_sequence = _normalize_sequence(vector.get("sequence") or "")
    if (
        not vector_sequence
        or set(vector_sequence) - set("ACGT")
        or vector.get("topology") != "circular"
        or int(vector.get("length_bp") or 0) != len(vector_sequence)
        or _normalize_checksum(vector.get("sequence_sha256"))
        != _normalize_checksum(_sequence_checksum(vector_sequence))
    ):
        raise ValueError("vector_design_vector_identity_conflict")

    cut_positions = linearization.get("cut_positions_0_based")
    if (
        not isinstance(cut_positions, list)
        or len(cut_positions) not in {1, 2}
        or len(set(cut_positions)) != len(cut_positions)
        or any(
            not isinstance(position, int)
            or isinstance(position, bool)
            or not 0 <= position < len(vector_sequence)
            for position in cut_positions
        )
    ):
        raise ValueError("vector_design_linearization_positions_invalid")
    if len(cut_positions) == 1:
        start = cut_positions[0]
        linearized = vector_sequence[start:] + vector_sequence[:start]
    else:
        start, end = cut_positions
        linearized = (
            vector_sequence[start:end]
            if start < end
            else vector_sequence[start:] + vector_sequence[:end]
        )
    if (
        int(linearization.get("linearized_length_bp") or 0) != len(linearized)
        or _normalize_checksum(linearization.get("linearized_sequence_sha256"))
        != _normalize_checksum(_sequence_checksum(linearized))
    ):
        raise ValueError("vector_design_linearized_sequence_conflict")

    left = arms.get("left") if isinstance(arms, dict) else None
    right = arms.get("right") if isinstance(arms, dict) else None
    if not isinstance(left, dict) or not isinstance(right, dict):
        raise ValueError("vector_design_homology_arms_missing")
    for label, arm, expected, vector_end, insert_end in (
        (
            "left",
            left,
            _normalize_sequence(left.get("sequence") or ""),
            "linearized_3_prime",
            "5_prime",
        ),
        (
            "right",
            right,
            _normalize_sequence(right.get("sequence") or ""),
            "linearized_5_prime",
            "3_prime",
        ),
    ):
        if (
            not 15 <= len(expected) <= 20
            or set(expected) - set("ACGT")
            or int(arm.get("length_bp") or 0) != len(expected)
            or _normalize_checksum(arm.get("sequence_sha256"))
            != _normalize_checksum(_sequence_checksum(expected))
            or arm.get("vector_end") != vector_end
            or arm.get("insert_end") != insert_end
        ):
            raise ValueError(f"vector_design_{label}_homology_arm_invalid")
    left_sequence = _normalize_sequence(left.get("sequence") or "")
    right_sequence = _normalize_sequence(right.get("sequence") or "")
    if left_sequence != linearized[-len(left_sequence) :]:
        raise ValueError("vector_design_left_arm_vector_end_conflict")
    if right_sequence != linearized[: len(right_sequence)]:
        raise ValueError("vector_design_right_arm_vector_end_conflict")

    expected_post = left_sequence + core_sequence + right_sequence
    expected_post_payload = candidate.get("expected_post_pcr_insert") or {}
    if (
        int(expected_post_payload.get("length_bp") or 0) != len(expected_post)
        or _normalize_checksum(expected_post_payload.get("sequence_sha256"))
        != _normalize_checksum(_sequence_checksum(expected_post))
    ):
        raise ValueError("vector_design_expected_post_pcr_insert_conflict")
    expected_construct = linearized + core_sequence
    construct_payload = candidate.get("expected_assembled_construct") or {}
    if (
        int(construct_payload.get("length_bp") or 0) != len(expected_construct)
        or _normalize_checksum(construct_payload.get("sequence_sha256"))
        != _normalize_checksum(_sequence_checksum(expected_construct))
        or construct_payload.get("canonical_origin")
        != "linearized_vector_5_prime"
    ):
        raise ValueError("vector_design_expected_construct_conflict")
    encoding_mode = "terminal_tails"
    assembly_target = expected_post
    assembly_target_payload: dict[str, Any] = {}
    core_start = len(left_sequence)
    core_end = core_start + len(core_sequence)
    if design_schema == "vector_assembly_design.v3":
        if (
            not str(selection.get("marker_gene") or "").strip()
            or not str(selection.get("antibiotic") or "").strip()
            or not isinstance(
                selection.get("working_plate_concentration_ug_ml"), (int, float)
            )
            or isinstance(selection.get("working_plate_concentration_ug_ml"), bool)
            or float(selection.get("working_plate_concentration_ug_ml")) <= 0
            or selection.get("confirmation_status") != "confirmed"
            or selection.get("confirmation_basis")
            not in {"vector_map", "user_confirmed"}
        ):
            raise ValueError("vector_design_selection_unconfirmed")
    else:
        contract = design.get("primerize_contract")
        contract = contract if isinstance(contract, dict) else {}
        contract_schema = contract.get("schema_version")
        legacy_contract_valid = (
            contract_schema == "paper_aligned_composite.v1"
            and contract.get("input_is_core_insert") is False
        )
        explicit_contract_valid = (
            contract_schema == "paper_aligned_composite.v2"
            and contract.get("cli_input_argument") == "--input"
            and contract.get("cli_input_scope") == "core_insert"
            and contract.get("cli_input_is_core_insert") is True
            and contract.get("engine_input_scope")
            == "expected_post_pcr_insert"
            and contract.get("engine_input_is_core_insert") is False
            and contract.get("engine_input_source")
            == "assembly_target.sequence"
            and contract.get("command_argument") == "--vector-design"
        )
        if (
            not (legacy_contract_valid or explicit_contract_valid)
            or contract.get("homology_arms_are_part_of_target") is not True
            or contract.get("homology_arms_are_terminal_primer_tails") is not False
            or contract.get("post_design_tail_injection_allowed") is not False
        ):
            raise ValueError("vector_design_primerize_contract_invalid")
        assembly_target_payload = candidate.get("assembly_target") or design.get(
            "assembly_target"
        )
        if not isinstance(assembly_target_payload, dict):
            raise ValueError("vector_design_assembly_target_missing")
        declared_target_sequence = _normalize_sequence(
            assembly_target_payload.get("sequence") or ""
        )
        composition = assembly_target_payload.get("composition")
        composition = composition if isinstance(composition, dict) else {}
        if (
            assembly_target_payload.get("scope") != "expected_post_pcr_insert"
            or assembly_target_payload.get("encoding_mode") != "target_encoded_homology"
            or declared_target_sequence != expected_post
            or int(assembly_target_payload.get("length_bp") or 0)
            != len(expected_post)
            or _normalize_checksum(assembly_target_payload.get("sequence_sha256"))
            != _normalize_checksum(_sequence_checksum(expected_post))
            or int(assembly_target_payload.get("core_start_0_based") or -1)
            != core_start
            or int(assembly_target_payload.get("core_end_0_based") or -1)
            != core_end
            or composition.get("order")
            != ["left_homology_arm", "core_insert", "right_homology_arm"]
            or _normalize_checksum(
                composition.get("left_homology_arm_sha256")
            )
            != _normalize_checksum(_sequence_checksum(left_sequence))
            or _normalize_checksum(composition.get("core_insert_sha256"))
            != _normalize_checksum(core_hash)
            or _normalize_checksum(
                composition.get("right_homology_arm_sha256")
            )
            != _normalize_checksum(_sequence_checksum(right_sequence))
        ):
            raise ValueError("vector_design_assembly_target_conflict")
        fasta_path = str(assembly_target_payload.get("fasta_path") or "")
        fasta_sha256 = _normalize_checksum(
            assembly_target_payload.get("fasta_sha256")
        )
        if not fasta_path or not os.path.isfile(fasta_path) or not fasta_sha256:
            raise ValueError("vector_design_assembly_target_fasta_missing")
        if _normalize_checksum(_file_checksum(fasta_path)) != fasta_sha256:
            raise ValueError("vector_design_assembly_target_fasta_sha256_conflict")
        _, fasta_sequence = read_input(fasta_path)
        if _normalize_sequence(fasta_sequence) != expected_post:
            raise ValueError("vector_design_assembly_target_fasta_sequence_conflict")
        encoding_mode = "target_encoded"
    return {
        "path": os.path.abspath(path),
        "sha256": _file_checksum(path),
        "schema_version": design_schema,
        "candidate": candidate,
        "left_arm": left_sequence,
        "right_arm": right_sequence,
        "encoding_mode": encoding_mode,
        "core_insert": {
            "length_bp": len(core_sequence),
            "sequence_sha256": core_hash,
        },
        "assembly_target": {
            "scope": "expected_post_pcr_insert",
            "encoding_mode": (
                "target_encoded_homology"
                if encoding_mode == "target_encoded"
                else "terminal_primer_tails"
            ),
            "sequence": assembly_target,
            "length_bp": len(assembly_target),
            "sequence_sha256": _sequence_checksum(assembly_target),
            "core_start_0_based": core_start,
            "core_end_0_based": core_end,
            "composition": (
                assembly_target_payload.get("composition")
                if isinstance(assembly_target_payload, dict)
                else {
                    "order": [
                        "left_homology_arm",
                        "core_insert",
                        "right_homology_arm",
                    ]
                }
            ),
        },
    }


def _apply_vector_homology_tails(
    primers: list[dict[str, Any]],
    *,
    left_arm: str,
    right_arm: str,
) -> None:
    if len(primers) < 2:
        raise ValueError("vector_homology_requires_at_least_two_primers")
    first = primers[0]
    last = primers[-1]
    if _primer_direction(first) != "F" or _primer_direction(last) != "R":
        raise ValueError("vector_homology_requires_terminal_F_R_primers")
    for primer, tail in (
        (first, left_arm),
        (last, _revcomp(right_arm)),
    ):
        annealing = _normalize_sequence(primer.get("sequence") or "")
        primer["annealing_sequence"] = annealing
        primer["annealing_length"] = len(annealing)
        primer["annealing_tm"] = primer.get("tm")
        primer["annealing_gc"] = primer.get("gc")
        primer["five_prime_tail"] = tail
        primer["five_prime_tail_sha256"] = _sequence_checksum(tail)
        primer["sequence"] = tail + annealing
        primer["length"] = len(primer["sequence"])
        primer["gc"] = calc_gc(primer["sequence"])


def _ensure_terminal_forward_reverse_pair(
    primers: list[dict[str, Any]],
    *,
    target_sequence: str,
    gene_id: str,
    min_tm: float,
    min_length: int,
    max_length: int,
) -> bool:
    """Make a reconstructable PCA design end in the required reverse primer.

    Both the native and fallback designers number oligos by alternating F/R.
    The number of oligos is sequence-dependent, so a valid reconstructed design
    can otherwise end on an odd-numbered forward oligo. Vector-cloning tails
    require physical boundary primers (5' F and 3' R); append a thermally ranked
    terminal reverse oligo and, when useful, shorten the preceding forward
    oligo so their intended overlap remains in the 15-35 bp design band.

    Returns True only when a reverse boundary primer was added.
    """

    if not primers:
        raise ValueError("vector_homology_requires_primers")
    if _primer_direction(primers[0]) != "F":
        raise ValueError("vector_homology_requires_initial_forward_primer")
    if _primer_direction(primers[-1]) == "R":
        return False
    if _primer_direction(primers[-1]) != "F":
        raise ValueError("vector_homology_terminal_primer_direction_invalid")

    target = _normalize_sequence(target_sequence)
    last = primers[-1]
    annealing = _normalize_sequence(
        last.get("annealing_sequence") or last.get("sequence") or ""
    )
    if not annealing or not target.endswith(annealing):
        raise ValueError("vector_homology_terminal_forward_primer_not_target_bound")

    declared_start = last.get("target_start")
    declared_end = last.get("target_end")
    last_start = len(target) - len(annealing)
    if isinstance(declared_start, int) and declared_start != last_start:
        raise ValueError("vector_homology_terminal_forward_coordinate_conflict")
    if isinstance(declared_end, int) and declared_end != len(target):
        raise ValueError("vector_homology_terminal_forward_coordinate_conflict")

    minimum = max(15, int(min_length))
    maximum = min(int(max_length), len(target))
    if minimum > maximum:
        raise ValueError("vector_homology_terminal_pair_length_constraints_unresolvable")

    # Candidate tuples are ranked fail-closed on reconstructability first,
    # then on the requested Tm, recommended overlap, and minimal perturbation
    # of the already verified final forward oligo.
    candidates: list[tuple[tuple[float, ...], dict[str, Any]]] = []
    requested_tm = max(float(min_tm), 55.0)
    for reverse_length in range(minimum, maximum + 1):
        reverse_start = len(target) - reverse_length
        reverse_annealing = target[reverse_start:]
        reverse_tm = calc_tm(reverse_annealing)
        overlap_min = 15
        overlap_max = min(35, reverse_length)
        for overlap in range(overlap_min, overlap_max + 1):
            forward_end = reverse_start + overlap
            forward_annealing = target[last_start:forward_end]
            forward_length = len(forward_annealing)
            if not minimum <= forward_length <= maximum:
                continue
            forward_tm = calc_tm(forward_annealing)
            thermal_tier = (
                0.0
                if forward_tm >= requested_tm and reverse_tm >= requested_tm
                else 1.0
                if forward_tm >= 55.0 and reverse_tm >= 55.0
                else 2.0
            )
            overlap_penalty = (
                0.0
                if 18 <= overlap <= 27
                else float(min(abs(overlap - 18), abs(overlap - 27)))
            )
            score = (
                thermal_tier,
                abs(forward_tm - requested_tm) + abs(reverse_tm - requested_tm),
                overlap_penalty,
                float(abs(len(annealing) - forward_length)),
                float(reverse_length),
            )
            candidates.append(
                (
                    score,
                    {
                        "forward_end": forward_end,
                        "forward_annealing": forward_annealing,
                        "forward_tm": forward_tm,
                        "reverse_start": reverse_start,
                        "reverse_annealing": reverse_annealing,
                        "reverse_tm": reverse_tm,
                        "overlap": overlap,
                    },
                )
            )
    if not candidates:
        raise ValueError("vector_homology_terminal_pair_unresolvable")

    _, selected = min(candidates, key=lambda item: item[0])
    forward_annealing = selected["forward_annealing"]
    overlap_sequence = target[
        selected["reverse_start"] : selected["forward_end"]
    ]
    last.update(
        {
            "sequence": forward_annealing,
            "target_start": last_start,
            "target_end": selected["forward_end"],
            "length": len(forward_annealing),
            "tm": selected["forward_tm"],
            "gc": calc_gc(forward_annealing),
            "overlap_len": selected["overlap"],
            "overlap_tm": calc_tm(overlap_sequence),
        }
    )

    reverse_annealing = selected["reverse_annealing"]
    reverse_sequence = _revcomp(reverse_annealing)
    primers.append(
        {
            "name": f"{gene_id}-{len(primers) + 1}R",
            "sequence": reverse_sequence,
            "direction": "R",
            "target_start": selected["reverse_start"],
            "target_end": len(target),
            "length": len(reverse_sequence),
            "tm": selected["reverse_tm"],
            "gc": calc_gc(reverse_sequence),
            "overlap_len": 0,
            "overlap_tm": None,
            "design_role": "terminal_reverse_boundary",
        }
    )
    return True


def _finalize_vector_homology_junction(
    vector_design: dict[str, Any],
    *,
    primers: list[dict[str, Any]],
    primer_set_sha256: str,
) -> dict[str, Any]:
    junction = copy.deepcopy(vector_design["candidate"])
    target_encoded = vector_design.get("encoding_mode") == "target_encoded"
    junction["schema_version"] = (
        "vector_homology_junction.v2"
        if target_encoded
        else "vector_homology_junction.v1"
    )
    junction["homology_arms"]["left"]["primer_name"] = primers[0]["name"]
    junction["homology_arms"]["right"]["primer_name"] = primers[-1]["name"]
    junction["primer_binding"] = {
        "mode": "target_encoded" if target_encoded else "terminal_tails",
        "status": "hash_bound",
        "first": {
            "name": primers[0]["name"],
            "sequence_sha256": _sequence_checksum(primers[0]["sequence"]),
        },
        "last": {
            "name": primers[-1]["name"],
            "sequence_sha256": _sequence_checksum(primers[-1]["sequence"]),
        },
        "primer_set_sha256": primer_set_sha256,
        "assembly_target_sha256": vector_design["assembly_target"][
            "sequence_sha256"
        ],
        "core_insert_sha256": vector_design["core_insert"]["sequence_sha256"],
    }
    junction["provenance"] = {
        "vector_design": {
            "path": vector_design["path"],
            "sha256": vector_design["sha256"],
        }
    }
    return junction


def _write_json(path: str, payload: dict) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)


def _write_primers_csv(path: str, primers: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["name", "sequence", "length", "tm", "gc"])
        writer.writeheader()
        for primer in primers:
            writer.writerow({
                "name": primer.get("name", ""),
                "sequence": primer.get("sequence", ""),
                "length": primer.get("length", ""),
                "tm": primer.get("tm", ""),
                "gc": primer.get("gc", ""),
            })


def calc_tm(seq: str) -> float:
    """Calculate Tm using BioPython nearest-neighbor or Wallace rule fallback."""
    if HAS_BIOPYTHON:
        try:
            return round(mt.Tm_NN(seq, nn_table=mt.DNA_NN3), 1)
        except Exception:
            pass
    # Wallace rule fallback
    a = seq.upper().count("A")
    t = seq.upper().count("T")
    g = seq.upper().count("G")
    c = seq.upper().count("C")
    if len(seq) < 14:
        return round(2 * (a + t) + 4 * (g + c), 1)
    return round(64.9 + 41 * (g + c - 16.4) / len(seq), 1)


def calc_gc(seq: str) -> float:
    if not seq:
        return 0.0
    gc = seq.upper().count("G") + seq.upper().count("C")
    return round(gc / len(seq), 4)


def _preprocess_fasta(filepath: str) -> str:
    """Fix FASTA files where \\n is a literal two-char sequence instead of newline."""
    with open(filepath, "r") as fh:
        raw = fh.read()
    lines = raw.strip().split("\n")
    if len(lines) == 1 and "\\n" in lines[0]:
        raw = lines[0].replace("\\n", "\n")
    return raw


def _parse_fasta_records(fasta_text: str) -> list[tuple[str, str]]:
    records: list[tuple[str, str]] = []
    gene_id, seq_lines = "", []
    for line in fasta_text.split("\n"):
        line = line.strip()
        if line.startswith(">"):
            if gene_id and seq_lines:
                records.append((gene_id, "".join(seq_lines)))
            gene_id = line[1:].split()[0]
            seq_lines = []
        elif line:
            seq_lines.append(line)
    if gene_id and seq_lines:
        records.append((gene_id, "".join(seq_lines)))
    return records


def _select_preferred_record(
    records: list[tuple[str, str]],
    preferred_ids: list[str],
) -> tuple[str, str]:
    if not records:
        return "", ""
    normalized = [item.strip().lower() for item in preferred_ids if item.strip()]
    matched_indexes: set[int] = set()
    for preferred in normalized:
        for index, (record_id, sequence) in enumerate(records):
            rid = record_id.strip().lower()
            # Headers may encode provenance as
            # ``slug|variant|source:ACCESSION|...``.  Match complete tokens so
            # an accession such as ``P1`` cannot silently select ``P10``.
            tokens = {rid}
            for token in re.split(r"[|,;\s]+", rid):
                if not token:
                    continue
                tokens.add(token)
                if ":" in token:
                    tokens.add(token.rsplit(":", 1)[-1])
            if preferred in tokens:
                matched_indexes.add(index)
    if len(matched_indexes) == 1:
        return records[next(iter(matched_indexes))]
    if len(matched_indexes) > 1:
        raise ValueError("selected_fasta_record_ambiguous")
    if len(records) > 1:
        raise ValueError("multi_record_fasta_requires_unique_approved_selection")
    return records[0]


def read_input(input_val: str, preferred_ids: list[str] | None = None) -> tuple:
    """Read input — returns (gene_id, sequence), preferring confirmed accessions."""
    if _is_existing_file(input_val):
        import io
        fasta_text = _preprocess_fasta(input_val)
        if HAS_BIOPYTHON:
            records = [
                (record.id, str(record.seq))
                for record in SeqIO.parse(io.StringIO(fasta_text), "fasta")
            ]
            return _select_preferred_record(records, preferred_ids or [])
        else:
            return _select_preferred_record(
                _parse_fasta_records(fasta_text),
                preferred_ids or [],
            )
        return "", ""
    else:
        return "input_sequence", input_val.strip()


def _should_use_native_primerize(args: argparse.Namespace, sequence_length: int) -> tuple[bool, str | None]:
    engine = str(getattr(args, "engine", "auto") or "auto")
    native_max_bp = int(getattr(args, "native_max_bp", 1000) or 1000)
    # The in-house thermodynamic overlap splitter (junction-Tm-equalised, repeat/
    # low-complexity-avoiding) is the primary designer here; native RiboKit
    # Primerize is used only when the library is present AND the construct is
    # within its native window (<=1000bp).
    _splitter = "thermodynamic overlap splitter"
    if engine == "fallback":
        return False, f"designed with {_splitter}"
    if not HAS_PRIMERIZE:
        return False, f"native Primerize not installed; designed with {_splitter}"
    if engine == "auto" and sequence_length > native_max_bp:
        return (
            False,
            (
                f"{sequence_length}bp exceeds native Primerize window "
                f"({native_max_bp}bp); designed with {_splitter}"
            ),
        )
    return True, None


def design_with_primerize(gene_id: str, sequence: str, min_tm: float,
                          min_length: int, max_length: int, _output_dir: str) -> dict:
    """Use primerize library for primer design."""
    prm_1d = primerize.Primerize_1D
    # Primerize prints progress ("Precalculating Tm matrix ...", "SUCCESS ...") to
    # stdout during design()/save(); redirect it so it never corrupts our JSON stdout.
    with contextlib.redirect_stdout(io.StringIO()):
        job = prm_1d.design(
            sequence,
            MIN_TM=min_tm,
            MIN_LENGTH=min_length,
            MAX_LENGTH=max_length,
            prefix=gene_id,
        )

        if not job.is_success:
            return {"success": False, "error": "Primerize design unsuccessful", "primers": []}

        # Do not call ``job.save`` here. Quality selection happens after native
        # design, and saving now would leak an unselected native ``*.txt`` file
        # into the canonical workspace when the bounded recovery wins. The
        # selected design is persisted below as hash-bound JSON and CSV.

    # Parse the ordered oligos from Primerize's primer_set list.
    primers = []
    primer_seqs = getattr(job, "primer_set", None) or []
    for i, seq in enumerate(primer_seqs):
        direction = "F" if i % 2 == 0 else "R"
        primers.append({
            "name": f"{gene_id}-{i+1}{direction}",
            "sequence": seq,
            "direction": direction,
            "length": len(seq),
            "tm": calc_tm(seq),
            "gc": calc_gc(seq),
        })

    # Treat an empty native result as a design failure so recovery can run.
    if not primers:
        return {"success": False, "error": "Primerize returned 0 primers", "primers": []}

    return {"success": True, "primers": primers}


def _complexity_penalty(s: str) -> float:
    """Penalty for repetitive / low-complexity sequence (bad for a PCA junction).

    A junction placed in a homopolymer run, a single-base-skewed window, or a
    di-nucleotide microsatellite mis-anneals or slips during cycling. Returns a
    non-negative score (0 = clean) used to steer cut selection away from such
    windows.
    """
    if len(s) < 4:
        return 1.0
    s = s.upper()
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    skew = max(0.0, (max(counts.values()) / len(s)) - 0.55)
    # longest homopolymer run
    run = mx = 1
    for i in range(1, len(s)):
        run = run + 1 if s[i] == s[i - 1] else 1
        mx = max(mx, run)
    homo = max(0, mx - 4) * 0.2
    # di-nucleotide repeat (e.g. ATATATAT)
    drun = dimx = 1
    for i in range(2, len(s)):
        drun = drun + 1 if s[i] == s[i - 2] else 1
        dimx = max(dimx, drun)
    dinuc = max(0, dimx - 6) * 0.1
    return skew * 3.0 + homo + dinuc


def design_fallback(gene_id: str, sequence: str, min_tm: float,
                    min_length: int, max_length: int) -> dict:
    """Overlap-based PCA primer design (used when native Primerize is absent).

    Improvements over the naive fixed-length splitter:
      * Junction Tm EQUALIZATION — each overlap (the region that actually anneals
        during polymerase cycling) is sized so its Tm lands near a common target
        (~60C, inside the accepted 55-65C band), minimising junction-Tm spread.
      * Repeat / low-complexity AVOIDANCE — cut positions are refined within a
        small window to steer junctions away from homopolymer / microsatellite /
        skewed regions (see `_complexity_penalty`).
      * Every full oligo still clears the Tm floor (oligo length keeps it warm).
    Emits per-oligo `overlap_len`/`overlap_tm` plus a `junction_tms` list so the
    validator can score the assembly-relevant junction Tm uniformity.
    """
    seq = sequence.upper()
    seq_len = len(seq)

    if seq_len < min_length:
        return {
            "success": False,
            "error_type": "fallback_geometry_conflict",
            "error": (
                f"Target length {seq_len}bp is shorter than the requested "
                f"minimum oligo length {min_length}bp"
            ),
            "primers": [],
        }

    if seq_len <= max_length:
        return {
            "success": True,
            "primers": [{
                "name": f"{gene_id}-1F",
                "sequence": seq,
                "direction": "F",
                "target_start": 0,
                "target_end": seq_len,
                "length": seq_len,
                "tm": calc_tm(seq),
                "gc": calc_gc(seq),
            }],
            "junction_tms": [],
        }

    # Oligo length and overlap length are different contracts. In particular,
    # a strategy's 42 bp minimum oligo must never become a 42 bp minimum
    # overlap. Keep junctions in their own practical 18-30 bp band.
    target_ov_tm = max(min_tm, 58.0)
    min_overlap = 18
    max_overlap = min(30, max_length - 1)
    if max_overlap < min_overlap:
        return {
            "success": False,
            "error_type": "fallback_geometry_conflict",
            "error": (
                "A split target requires max_length >= 19bp so an 18bp "
                "junction can overlap while target coordinates still advance"
            ),
            "primers": [],
        }

    nominal_length = min(max_length, 50)
    best_cost: list[float | None] = [None] * (seq_len + 1)
    choices: list[dict[str, Any] | None] = [None] * (seq_len + 1)

    # Dynamic programming searches a finite acyclic coordinate graph. Every
    # transition advances next_start > current_start, every oligo obeys the
    # requested min/max length, and the terminal oligo is rebalanced inside the
    # same constraints instead of being allowed to become an undersized tail.
    # Completed candidates receive the full independent hard-risk preflight;
    # path history is deliberately not pruned from an incomplete DP state.
    for start in range(seq_len - 1, -1, -1):
        remaining = seq_len - start
        if min_length <= remaining <= max_length:
            best_cost[start] = abs(remaining - nominal_length) * 0.02
            choices[start] = {
                "end": seq_len,
                "next_start": seq_len,
                "overlap": 0,
                "overlap_tm": 0.0,
            }

        maximum_nonterminal_length = min(max_length, seq_len - start - 1)
        for oligo_length in range(min_length, maximum_nonterminal_length + 1):
            end = start + oligo_length
            available_overlap = min(max_overlap, oligo_length - 1)
            for overlap in range(min_overlap, available_overlap + 1):
                next_start = end - overlap
                if next_start <= start or best_cost[next_start] is None:
                    continue
                overlap_sequence = seq[next_start:end]
                overlap_tm = calc_tm(overlap_sequence)
                local_cost = (
                    abs(overlap_tm - target_ov_tm)
                    + 3.0 * _complexity_penalty(overlap_sequence)
                    + abs(oligo_length - nominal_length) * 0.02
                    + 0.1
                )
                total_cost = local_cost + float(best_cost[next_start])
                current_cost = best_cost[start]
                candidate_key = (
                    total_cost,
                    abs(oligo_length - nominal_length),
                    abs(overlap - 24),
                    -oligo_length,
                    overlap,
                )
                current = choices[start]
                current_key = (
                    float(current_cost),
                    abs(int(current["end"]) - start - nominal_length),
                    abs(int(current["overlap"]) - 24),
                    -(int(current["end"]) - start),
                    int(current["overlap"]),
                ) if current is not None and current_cost is not None else None
                if current_key is None or candidate_key < current_key:
                    best_cost[start] = total_cost
                    choices[start] = {
                        "end": end,
                        "next_start": next_start,
                        "overlap": overlap,
                        "overlap_tm": overlap_tm,
                    }

    if choices[0] is None:
        return {
            "success": False,
            "error_type": "fallback_geometry_conflict",
            "error": (
                f"No finite PCA split satisfies oligo length {min_length}-"
                f"{max_length}bp and overlap {min_overlap}-{max_overlap}bp for "
                f"a {seq_len}bp target"
            ),
            "primers": [],
        }

    primers: list[dict[str, Any]] = []
    junction_tms: list[float] = []
    start = 0
    visited: set[int] = set()
    iteration_limit = seq_len + 1
    while start < seq_len:
        if start in visited or len(primers) >= iteration_limit:
            return {
                "success": False,
                "error_type": "fallback_progress_conflict",
                "error": "Fallback splitter violated its finite progress invariant",
                "primers": [],
            }
        visited.add(start)
        choice = choices[start]
        if choice is None:
            return {
                "success": False,
                "error_type": "fallback_geometry_conflict",
                "error": f"Fallback splitter has no continuation from target offset {start}",
                "primers": [],
            }
        end = int(choice["end"])
        next_start = int(choice["next_start"])
        overlap = int(choice["overlap"])
        overlap_tm = float(choice["overlap_tm"])
        oligo_length = end - start
        if (
            not min_length <= oligo_length <= max_length
            or end > seq_len
            or (end < seq_len and next_start <= start)
        ):
            return {
                "success": False,
                "error_type": "fallback_progress_conflict",
                "error": "Fallback splitter produced a nonconforming coordinate transition",
                "primers": [],
            }

        index = len(primers) + 1
        direction = "F" if index % 2 == 1 else "R"
        target_segment = seq[start:end]
        oligo = target_segment if direction == "F" else _revcomp(target_segment)
        primers.append(
            {
                "name": f"{gene_id}-{index}{direction}",
                "sequence": oligo,
                "direction": direction,
                "target_start": start,
                "target_end": end,
                "length": len(oligo),
                "tm": calc_tm(oligo),
                "gc": calc_gc(oligo),
                "overlap_len": overlap,
                "overlap_tm": round(overlap_tm, 1) if overlap else None,
            }
        )
        if end >= seq_len:
            break
        junction_tms.append(round(overlap_tm, 1))
        start = next_start

    return {"success": True, "primers": primers, "junction_tms": junction_tms}


def main():
    parser = argparse.ArgumentParser(description="PCA primer design")
    parser.add_argument("--input", required=True, help="DNA sequence or FASTA file")
    parser.add_argument("--min-tm", type=float, default=60.0, help="Min Tm (default: 60.0)")
    parser.add_argument("--min-length", type=int, default=15, help="Min primer length (default: 15)")
    parser.add_argument("--max-length", type=int, default=60, help="Max primer length (default: 60)")
    parser.add_argument("--output-dir", default="", help="Output directory for primer files")
    parser.add_argument(
        "--assembly-mode",
        choices=["unknown", "gene_only_pca", "vector_cloning"],
        default="unknown",
        help=(
            "Final construct intent selected before primer design. New gene-assembly "
            "workflows must pass gene_only_pca or vector_cloning explicitly."
        ),
    )
    parser.add_argument(
        "--vector-design",
        default="",
        help=(
            "Exact reviewed vector_assembly_design.v4 JSON. Its verified "
            "left-arm + core + right-arm assembly target is passed directly to "
            "Primerize. Legacy v3 artifacts remain readable with their original "
            "terminal-tail semantics."
        ),
    )
    parser.add_argument(
        "--engine",
        choices=["auto", "primerize", "fallback"],
        default=os.getenv("PRIMERIZE_ENGINE", "auto"),
        help="Design engine. auto uses native Primerize only below --native-max-bp.",
    )
    parser.add_argument(
        "--native-max-bp",
        type=int,
        default=int(os.getenv("PRIMERIZE_NATIVE_MAX_BP", "1000")),
        help="Maximum sequence length for native Primerize in auto mode.",
    )
    parser.add_argument(
        "--disable-quality-recovery",
        action="store_true",
        help=(
            "Disable the single bounded native-to-splitter quality retry. "
            "Intended only for controlled diagnostics; persisted designs still "
            "require independent validation."
        ),
    )
    args = parser.parse_args()

    parameter_errors: list[str] = []
    if not 15 <= args.min_length <= 60:
        parameter_errors.append("--min-length must be within 15-60 bp")
    if not 15 <= args.max_length <= 60:
        parameter_errors.append("--max-length must be within 15-60 bp")
    if args.min_length > args.max_length:
        parameter_errors.append("--min-length cannot exceed --max-length")
    if parameter_errors:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_type": "primer_parameter_contract",
                    "error": "; ".join(parameter_errors),
                    "allowed_annealing_length_bp": {"min": 15, "max": 60},
                    "success": False,
                    "primers": [],
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    assembly_mode = args.assembly_mode
    if assembly_mode == "unknown" and args.vector_design:
        # Backward-compatible inference is allowed only from a concrete vector
        # design artifact. Absence of a vector is never interpreted as gene-only.
        assembly_mode = "vector_cloning"
    if assembly_mode == "gene_only_pca" and args.vector_design:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_type": "construct_intent_conflict",
                    "error": "gene_only_pca cannot consume --vector-design",
                    "success": False,
                    "primers": [],
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)
    if assembly_mode == "vector_cloning" and not args.vector_design:
        print(
            json.dumps(
                {
                    "status": "requires_input",
                    "error_type": "vector_design_required",
                        "error": (
                            "vector_cloning requires the exact reviewed "
                            "vector_assembly_design artifact via --vector-design "
                            "before Primerize"
                        ),
                    "required_inputs": ["vector_design"],
                    "success": False,
                    "primers": [],
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    if args.vector_design and not args.output_dir:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_type": "vector_design_conflict",
                    "error": "--vector-design requires --output-dir for the finalized junction artifact",
                    "success": False,
                    "primers": [],
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    input_slug = _input_slug_from_path(args.input)
    identity_metadata = _identity_metadata_for_input(args.input, input_slug)
    preferred_ids = _collect_preferred_record_ids(identity_metadata)
    try:
        gene_id, sequence = read_input(args.input, preferred_ids=preferred_ids)
    except ValueError as exc:
        print(json.dumps({
            "status": "error",
            "error_type": "sequence_identity_conflict",
            "error": str(exc),
            "success": False,
            "primers": [],
        }, ensure_ascii=False))
        sys.exit(1)
    sequence = _normalize_sequence(sequence)
    if not sequence:
        print(json.dumps({
            "status": "error",
            "error": "No sequence found in input",
            "success": False,
            "primers": [],
        }))
        sys.exit(1)

    sequence_errors = _validate_sequence(sequence)
    if sequence_errors:
        print(json.dumps({
            "status": "error",
            "error": "; ".join(sequence_errors),
            "success": False,
            "primers": [],
        }, ensure_ascii=False))
        sys.exit(1)

    gene_slug = _slugify(
        str(identity_metadata.get("requested_target") or identity_metadata.get("requested_variant") or "")
        or input_slug
        or gene_id
    )
    # Keep the biological target slug in the payload, but bind persisted
    # artifacts to the instance-scoped input namespace when this is a modern
    # receipt-bound workflow.  The execution contract and validator consume
    # ``{sequence_output_slug}_primer_design.json``; writing only
    # ``{gene_slug}_primer_design.json`` aliases same-target candidates.
    output_slug = _artifact_output_slug(input_slug, gene_slug)
    upstream_metadata = _find_upstream_metadata(args.input, gene_slug, input_slug)
    source_input = args.input if _is_existing_file(args.input) else "inline_sequence"
    try:
        input_binding = _validate_input_binding(
            sequence,
            identity_metadata,
            upstream_metadata,
        )
    except ValueError as exc:
        print(json.dumps({
            "status": "error",
            "error_type": "sequence_identity_conflict",
            "error": str(exc),
            "success": False,
            "primers": [],
        }, ensure_ascii=False))
        sys.exit(1)

    vector_design_binding: dict[str, Any] | None = None
    if args.vector_design:
        try:
            vector_design_binding = _validated_vector_design(
                args.vector_design,
                core_sequence=sequence,
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            print(
                json.dumps(
                    {
                        "status": "error",
                        "error_type": "vector_design_conflict",
                        "error": str(exc),
                        "success": False,
                        "primers": [],
                    },
                    ensure_ascii=False,
                )
            )
            sys.exit(1)

    vector_homology_encoding = (
        str(vector_design_binding.get("encoding_mode") or "")
        if vector_design_binding is not None
        else "not_required"
    )
    design_sequence = (
        str(vector_design_binding["assembly_target"]["sequence"])
        if vector_design_binding is not None
        and vector_homology_encoding == "target_encoded"
        else sequence
    )

    use_native, fallback_note = _should_use_native_primerize(
        args, len(design_sequence)
    )
    if use_native:
        effective_engine = "primerize"
        result = design_with_primerize(
            gene_id,
            design_sequence,
            args.min_tm,
            args.min_length,
            args.max_length,
            args.output_dir,
        )
        if not result["success"]:
            # Primerize can fail to produce a layout for otherwise valid input.
            result = design_fallback(
                gene_id,
                design_sequence,
                args.min_tm,
                args.min_length,
                args.max_length,
            )
            result["note"] = "Primerize design failed, used fallback overlap-based splitter"
            effective_engine = "thermodynamic_overlap_splitter"
    else:
        effective_engine = "thermodynamic_overlap_splitter"
        result = design_fallback(
            gene_id,
            design_sequence,
            args.min_tm,
            args.min_length,
            args.max_length,
        )
        result["note"] = fallback_note or "used fallback overlap-based splitter"

    if not result.get("success"):
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_type": result.get("error_type") or "primer_design_failed",
                    "error": result.get("error") or "Primer design failed",
                    "success": False,
                    "primers": [],
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    _annotate_target_coordinates(result.get("primers", []), design_sequence)
    reconstruction = reconstruct_primer_target(
        result.get("primers", []),
        expected_length=len(design_sequence),
    )
    if (
        use_native
        and (
            reconstruction.get("status") != "verified"
            or reconstruction.get("sequence") != design_sequence
        )
    ):
        result = design_fallback(
            gene_id,
            design_sequence,
            args.min_tm,
            args.min_length,
            args.max_length,
        )
        result["note"] = (
            "native Primerize oligos did not reconstruct the target; used "
            "verified thermodynamic overlap splitter"
        )
        effective_engine = "thermodynamic_overlap_splitter"
        _annotate_target_coordinates(result.get("primers", []), design_sequence)
        reconstruction = reconstruct_primer_target(
            result.get("primers", []),
            expected_length=len(design_sequence),
        )
    if (
        reconstruction.get("status") != "verified"
        or reconstruction.get("sequence") != design_sequence
    ):
        print(json.dumps({
            "status": "error",
            "error_type": "primer_reconstruction_conflict",
            "error": reconstruction.get("reason") or "oligos do not reconstruct target",
            "success": False,
            "primers": [],
        }, ensure_ascii=False))
        sys.exit(1)

    if vector_design_binding is not None:
        try:
            terminal_pair_adjusted = _ensure_terminal_forward_reverse_pair(
                result.get("primers", []),
                target_sequence=design_sequence,
                gene_id=gene_id,
                min_tm=args.min_tm,
                min_length=args.min_length,
                max_length=args.max_length,
            )
            reconstruction = reconstruct_primer_target(
                result.get("primers", []),
                expected_length=len(design_sequence),
            )
            if (
                reconstruction.get("status") != "verified"
                or reconstruction.get("sequence") != design_sequence
            ):
                raise ValueError(
                    "vector_homology_terminal_pair_reconstruction_conflict:"
                    + str(reconstruction.get("reason") or "unknown")
                )
            if vector_homology_encoding == "terminal_tails":
                _apply_vector_homology_tails(
                    result.get("primers", []),
                    left_arm=vector_design_binding["left_arm"],
                    right_arm=vector_design_binding["right_arm"],
                )
        except ValueError as exc:
            print(
                json.dumps(
                    {
                        "status": "error",
                        "error_type": "vector_design_conflict",
                        "error": str(exc),
                        "success": False,
                        "primers": [],
                    },
                    ensure_ascii=False,
                )
            )
            sys.exit(1)
    else:
        terminal_pair_adjusted = False

    design_attempts = [
        _quality_attempt(
            attempt=1,
            engine=effective_engine,
            primers=result.get("primers", []),
            min_tm=args.min_tm,
            min_length=args.min_length,
            max_length=args.max_length,
            reconstruction_status=str(reconstruction.get("status") or "unknown"),
            reconstructed_sequence=str(reconstruction.get("sequence") or ""),
            expected_sequence=design_sequence,
            vector_homology_encoding=vector_homology_encoding,
        )
    ]
    initial_risks = design_attempts[0]["hard_quality_risks"]
    design_search_status = "not_needed"
    selected_attempt = 1

    # A persisted warning still requires expert review, but a hard Tm,
    # requested-length, or unintended-complement layout risk is redesignable
    # without changing the approved target. Search exactly one deterministic
    # alternative and keep it only when it removes every designer-preflight
    # hard risk. The independent validator remains the final authority after
    # the artifact is written.
    if (
        effective_engine == "primerize"
        and initial_risks
        and not args.disable_quality_recovery
    ):
        recovery_result = design_fallback(
            gene_id,
            design_sequence,
            args.min_tm,
            args.min_length,
            args.max_length,
        )
        recovery_error = (
            str(recovery_result.get("error") or "quality recovery design failed")
            if not recovery_result.get("success")
            else ""
        )
        _annotate_target_coordinates(
            recovery_result.get("primers", []), design_sequence
        )
        recovery_reconstruction = reconstruct_primer_target(
            recovery_result.get("primers", []),
            expected_length=len(design_sequence),
        )
        recovery_terminal_adjusted = False
        if (
            not recovery_error
            and (
            recovery_reconstruction.get("status") != "verified"
            or recovery_reconstruction.get("sequence") != design_sequence
            )
        ):
            recovery_error = str(
                recovery_reconstruction.get("reason")
                or "recovery oligos do not reconstruct target"
            )
        elif not recovery_error and vector_design_binding is not None:
            try:
                recovery_terminal_adjusted = _ensure_terminal_forward_reverse_pair(
                    recovery_result.get("primers", []),
                    target_sequence=design_sequence,
                    gene_id=gene_id,
                    min_tm=args.min_tm,
                    min_length=args.min_length,
                    max_length=args.max_length,
                )
                recovery_reconstruction = reconstruct_primer_target(
                    recovery_result.get("primers", []),
                    expected_length=len(design_sequence),
                )
                if (
                    recovery_reconstruction.get("status") != "verified"
                    or recovery_reconstruction.get("sequence") != design_sequence
                ):
                    raise ValueError(
                        "quality_recovery_reconstruction_conflict:"
                        + str(
                            recovery_reconstruction.get("reason") or "unknown"
                        )
                    )
                if vector_homology_encoding == "terminal_tails":
                    _apply_vector_homology_tails(
                        recovery_result.get("primers", []),
                        left_arm=vector_design_binding["left_arm"],
                        right_arm=vector_design_binding["right_arm"],
                    )
            except ValueError as exc:
                recovery_error = str(exc)

        recovery_attempt = _quality_attempt(
            attempt=2,
            engine="thermodynamic_overlap_splitter",
            primers=recovery_result.get("primers", []),
            min_tm=args.min_tm,
            min_length=args.min_length,
            max_length=args.max_length,
            reconstruction_status=str(
                recovery_reconstruction.get("status") or "unknown"
            ),
            reconstructed_sequence=str(
                recovery_reconstruction.get("sequence") or ""
            ),
            expected_sequence=design_sequence,
            vector_homology_encoding=vector_homology_encoding,
        )
        if recovery_error:
            recovery_attempt["error"] = recovery_error
        design_attempts.append(recovery_attempt)
        if _quality_recovery_is_improvement(
            design_attempts[0],
            recovery_attempt,
            recovery_error=recovery_error,
        ):
            result = recovery_result
            reconstruction = recovery_reconstruction
            terminal_pair_adjusted = recovery_terminal_adjusted
            effective_engine = "thermodynamic_overlap_splitter"
            selected_attempt = 2
            design_search_status = "recovered"
            result["note"] = (
                "Native Primerize had a hard designer-preflight Tm, requested-"
                "length, or unintended-complement risk; selected the single "
                "verified thermodynamic overlap-splitter recovery candidate"
            )
        else:
            design_search_status = "exhausted"
    elif effective_engine == "primerize" and initial_risks:
        design_search_status = "disabled"
    elif effective_engine != "primerize":
        design_search_status = "not_applicable"

    design_attempts[selected_attempt - 1]["selected"] = True
    primer_count = len(result.get("primers", []))
    primer_set_checksum = _primer_set_checksum(result.get("primers", []))
    selected_attempt_record = design_attempts[selected_attempt - 1]
    if (
        selected_attempt_record.get("primer_set_sha256") != primer_set_checksum
        or not (selected_attempt_record.get("reconstructed_target") or {}).get(
            "matches_expected"
        )
        or (selected_attempt_record.get("annealing_length_conformance") or {}).get(
            "status"
        )
        != "verified"
    ):
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_type": "design_search_binding_conflict",
                    "error": (
                        "Selected design-search attempt is not hash-bound to the "
                        "persisted primer set, reconstructed target, and requested "
                        "annealing-length contract"
                    ),
                    "success": False,
                    "primers": [],
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    vector_junction_ref: dict[str, Any] | None = None
    if vector_design_binding is not None:
        os.makedirs(args.output_dir, exist_ok=True)
        vector_junction_path = os.path.join(
            args.output_dir, f"{output_slug}_vector_homology_junction.json"
        )
        vector_junction = _finalize_vector_homology_junction(
            vector_design_binding,
            primers=result.get("primers", []),
            primer_set_sha256=primer_set_checksum,
        )
        _write_json(vector_junction_path, vector_junction)
        vector_junction_ref = {
            "path": vector_junction_path,
            "sha256": _file_checksum(vector_junction_path),
            "schema_version": str(vector_junction.get("schema_version") or ""),
        }
        # Keep the historical target-scoped filename available for legacy
        # consumers, while the hash-bound canonical reference above remains
        # instance-scoped.  Never replace the canonical file with this alias.
        target_junction_path = os.path.join(
            args.output_dir, f"{gene_slug}_vector_homology_junction.json"
        )
        if os.path.abspath(target_junction_path) != os.path.abspath(vector_junction_path):
            _write_json(target_junction_path, vector_junction)
        for attempt_record in design_attempts:
            attempt_vector = attempt_record["vector_homology"]
            if attempt_record["selected"]:
                attempt_vector.update(
                    {
                        "junction_binding_status": "hash_bound",
                        "junction_artifact_sha256": vector_junction_ref["sha256"],
                        "junction_primer_set_sha256": primer_set_checksum,
                    }
                )
            elif attempt_vector["terminal_tail_status"] in {
                "terminal_tails_present",
                "target_encoded",
            }:
                attempt_vector["junction_binding_status"] = "not_selected"

    design_search = {
        "schema_version": "primerize_design_search.v1",
        "policy": "bounded_hard_quality_recovery_v1",
        "status": design_search_status,
        "requested_engine": args.engine,
        "selected_engine": effective_engine,
        "selected_attempt": selected_attempt,
        "selected_primer_set_sha256": primer_set_checksum,
        "selected_reconstructed_target_sha256": (
            selected_attempt_record["reconstructed_target"]["sha256"]
        ),
        "attempt_count": len(design_attempts),
        "max_attempts": 2,
        "authoritative_validation_required": True,
        "attempts": design_attempts,
    }
    # Estimate assembly steps
    assembly_counts = [primer_count]
    n = primer_count
    while n > 1:
        n = (n + 1) // 2
        assembly_counts.append(n)
    if primer_count > 1:
        middle = " -> ".join(str(count) for count in assembly_counts[1:-1])
        assembly_desc = f"{primer_count} primers"
        if middle:
            assembly_desc += f" -> {middle}"
        assembly_desc += " -> 1 full-length gene"
    else:
        assembly_desc = f"{primer_count} primer(s)"

    lengths = [p.get("length", 0) for p in result.get("primers", [])]
    tms = [p.get("tm", 0) for p in result.get("primers", []) if p.get("tm")]
    metrics = {
        "gene_id": gene_id,
        "gene_slug": gene_slug,
        "strategy": "PCA",
        "gene_length": len(design_sequence),
        "sequence_checksum": _sequence_checksum(design_sequence),
        "input_sequence_sha256": _sequence_checksum(sequence),
        "core_insert_length_bp": len(sequence),
        "core_insert_sequence_sha256": _sequence_checksum(sequence),
        "assembly_target_length_bp": len(design_sequence),
        "assembly_target_sequence_sha256": _sequence_checksum(design_sequence),
        "assembly_target_scope": (
            "expected_post_pcr_insert"
            if vector_homology_encoding == "target_encoded"
            else "core_insert"
        ),
        "primer_set_sha256": primer_set_checksum,
        "input_binding_status": input_binding["status"],
        "sequence_reconstruction_status": reconstruction["status"],
        "vector_homology_status": (
            "verified"
            if vector_junction_ref is not None
            else "not_required"
            if assembly_mode == "gene_only_pca"
            else "unresolved"
        ),
        "terminal_primer_pair_status": (
            "adjusted_and_verified"
            if terminal_pair_adjusted
            else "verified"
            if vector_design_binding is not None
            else "not_required"
        ),
        "assembly_mode": assembly_mode,
        "design_engine": effective_engine,
        "design_search_status": design_search_status,
        "primer_count": primer_count,
        "min_length": min(lengths) if lengths else 0,
        "max_length": max(lengths) if lengths else 0,
        "min_tm": min(tms) if tms else 0,
        "max_tm": max(tms) if tms else 0,
        "assembly_steps": assembly_desc,
    }

    output_schema_version = (
        "primerize_pca.v2"
        if vector_homology_encoding == "target_encoded"
        else "primerize_pca.v1"
    )
    full_output = {
        "schema_version": output_schema_version,
        "strategy": "PCA",
        "assembly_method": "PCA",
        "assembly_mode": assembly_mode,
        "construct_intent": {
            "mode": assembly_mode,
            "source": (
                "explicit_cli"
                if args.assembly_mode != "unknown"
                else "vector_design_inference"
                if args.vector_design
                else "legacy_unresolved"
            ),
        },
        "gene_id": gene_id,
        "gene_slug": gene_slug,
        "gene_length": len(design_sequence),
        "sequence_checksum": _sequence_checksum(design_sequence),
        "input_sequence_sha256": _sequence_checksum(sequence),
        "core_insert": {
            "scope": "approved_optimized_core_insert",
            "length_bp": len(sequence),
            "sequence_sha256": _sequence_checksum(sequence),
            "target_start_0_based": (
                int(vector_design_binding["assembly_target"]["core_start_0_based"])
                if vector_design_binding is not None
                and vector_homology_encoding == "target_encoded"
                else 0
            ),
            "target_end_0_based": (
                int(vector_design_binding["assembly_target"]["core_end_0_based"])
                if vector_design_binding is not None
                and vector_homology_encoding == "target_encoded"
                else len(sequence)
            ),
            "input_binding": input_binding,
        },
        "assembly_target": {
            "scope": (
                "expected_post_pcr_insert"
                if vector_homology_encoding == "target_encoded"
                else "core_insert"
            ),
            "encoding_mode": (
                "target_encoded_homology"
                if vector_homology_encoding == "target_encoded"
                else "identity_target"
            ),
            "length_bp": len(design_sequence),
            "sequence_sha256": _sequence_checksum(design_sequence),
            "composition": (
                vector_design_binding["assembly_target"].get("composition")
                if vector_design_binding is not None
                and vector_homology_encoding == "target_encoded"
                else {"order": ["core_insert"]}
            ),
        },
        "primer_set_sha256": primer_set_checksum,
        "input_binding": input_binding,
        "design_parameters": {
            "requested_engine": args.engine,
            "selected_engine": effective_engine,
            "native_max_bp": int(args.native_max_bp),
            "min_tm_c": float(args.min_tm),
            "min_length_bp": int(args.min_length),
            "max_length_bp": int(args.max_length),
            "quality_recovery_enabled": not args.disable_quality_recovery,
        },
        "design_search": design_search,
        "sequence_reconstruction": {
            "status": reconstruction["status"],
            "reason": reconstruction["reason"],
            "length": len(reconstruction["sequence"]),
            "sha256": _sequence_checksum(reconstruction["sequence"]),
        },
        "source_input": source_input,
        "source_input_file_sha256": (
            _file_checksum(args.input) if _is_existing_file(args.input) else None
        ),
        "source_record_id": gene_id,
        "preferred_record_ids": preferred_ids,
        "provenance": {
            "sequence_identity": upstream_metadata.get("sequence_identity"),
            "sequence_identity_approval": upstream_metadata.get(
                "sequence_identity_approval"
            ),
            "optimization_report": upstream_metadata.get("optimization_report"),
            "vector_design": (
                {
                    "path": vector_design_binding["path"],
                    "sha256": vector_design_binding["sha256"],
                }
                if vector_design_binding is not None
                else None
            ),
            "vector_homology_junction": vector_junction_ref,
        },
        "primer_count": primer_count,
        "metrics": metrics,
        "success": result.get("success", False),
        "primers": result.get("primers", []),
        "assembly_steps": assembly_desc,
        "validation": {
            "status": "not_run",
            "recommended_command": "python /home/user/skills/primerize-pca/scripts/validate_primers.py --input <primer_design_json>",
        },
    }
    if "note" in result:
        full_output["note"] = result["note"]

    # Write full results to output-dir if specified
    output_files = {}
    if args.output_dir:
        os.makedirs(args.output_dir, exist_ok=True)
        json_file = os.path.join(args.output_dir, f"{output_slug}_primer_design.json")
        target_json_file = os.path.join(
            args.output_dir, f"{gene_slug}_primer_design.json"
        )
        generic_json_file = os.path.join(args.output_dir, "primer_design.json")
        full_output["validation"]["recommended_command"] = (
            "python /home/user/skills/primerize-pca/scripts/validate_primers.py "
            f"--input {json_file}"
        )
        _write_json(json_file, full_output)
        if os.path.abspath(target_json_file) != os.path.abspath(json_file):
            _write_json(target_json_file, full_output)
        if os.path.abspath(generic_json_file) != os.path.abspath(json_file):
            _write_json(generic_json_file, full_output)
        output_files["primer_design_json"] = json_file
        output_files["primer_design_alias_json"] = generic_json_file

        # Also write a CSV for convenience
        csv_file = os.path.join(args.output_dir, f"{output_slug}_primers.csv")
        target_csv_file = os.path.join(args.output_dir, f"{gene_slug}_primers.csv")
        generic_csv_file = os.path.join(args.output_dir, "primers.csv")
        _write_primers_csv(csv_file, result.get("primers", []))
        if os.path.abspath(target_csv_file) != os.path.abspath(csv_file):
            _write_primers_csv(target_csv_file, result.get("primers", []))
        if os.path.abspath(generic_csv_file) != os.path.abspath(csv_file):
            _write_primers_csv(generic_csv_file, result.get("primers", []))
        output_files["primers_csv"] = csv_file
        output_files["primers_alias_csv"] = generic_csv_file
        if vector_junction_ref is not None:
            output_files["vector_homology_junction"] = vector_junction_ref["path"]

    # Stdout: compact summary (<2KB)
    primers = result.get("primers", [])

    summary = {
        "status": "success" if result.get("success") else "error",
        "summary": (
            f"Designed {primer_count} primers for {gene_id} "
            f"({len(design_sequence)}bp physical PCA target; "
            f"{len(sequence)}bp core insert)"
        ),
        "output_files": output_files,
        "metrics": metrics,
        "design_search": {
            "status": design_search_status,
            "selected_engine": effective_engine,
            "selected_attempt": selected_attempt,
            "attempt_count": len(design_attempts),
        },
        "error": None if result.get("success") else result.get("error", "Design failed"),
    }
    if args.output_dir and result.get("success"):
        summary["output_artifacts"] = [
            {
                "role": "primer_design_json",
                "path": output_files["primer_design_json"],
                "sha256": _file_checksum(output_files["primer_design_json"]),
                "schema_version": output_schema_version,
            },
            {
                "role": "primer_design_csv",
                "path": output_files["primers_csv"],
                "sha256": _file_checksum(output_files["primers_csv"]),
            },
        ]
    if "note" in result:
        summary["note"] = result["note"]

    # If no output dir, include full primers in stdout (backward compat)
    if not args.output_dir:
        summary["primers"] = primers

    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
