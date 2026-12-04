#!/usr/bin/env python3
"""Resolve UniProt EMBL cross-references against exact ENA CDS records.

This bridge is intentionally narrower than a name search.  It consumes one
explicit UniProt protein candidate, fetches a bounded set of that candidate's
INSDC/EMBL cross-references by exact accession, and retains only annotated CDS
features whose deterministic translation is identical to the UniProt canonical
protein sequence.

The bridge never treats cross-reference order as identity evidence.  Every
attempted accession and CDS feature remains in the audit manifest, including
provider failures and translation mismatches.  A companion ENA-shaped result
artifact can be passed directly to ``resolve_multisource_identity.py``.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import urllib.parse
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any


_REPO_ROOT = Path(__file__).resolve().parents[3]
if (_REPO_ROOT / "contracts").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from contracts.sequence_identity import extract_insdc_location, normalize_sequence


SCHEMA_VERSION = "uniprot_ena_crossref_bridge.v1"
DEFAULT_MAX_ACCESSIONS = 8
MAX_ACCESSIONS_HARD_LIMIT = 20
_ACCESSION_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.\d+)?$")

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

# Tables 1 and 11 have the same amino-acid mapping.  Their documented start
# codons differ, and a complete INSDC CDS translates an alternative initiator
# as methionine.
_START_CODONS = {
    1: {"ATG", "CTG", "TTG"},
    11: {"ATG", "ATA", "ATC", "ATT", "CTG", "GTG", "TTG"},
}


def _sha256(sequence: str) -> str:
    return hashlib.sha256(sequence.encode("ascii")).hexdigest()


def _canonical_protein(sequence: object) -> str:
    protein = normalize_sequence(str(sequence or ""))
    if protein.endswith("*"):
        protein = protein[:-1]
    if not protein or "*" in protein or re.search(r"[^A-Z]", protein):
        raise ValueError("UniProt canonical protein sequence is missing or invalid")
    return protein


def _translate_complete_cds(sequence: str, translation_table: int | None) -> str:
    dna = normalize_sequence(sequence).replace("U", "T")
    table = translation_table or 1
    if table not in _START_CODONS:
        raise ValueError(f"unsupported_translation_table:{table}")
    if not dna or re.search(r"[^ACGT]", dna):
        raise ValueError("ambiguous_or_invalid_cds_sequence")
    if len(dna) % 3:
        raise ValueError("cds_length_not_multiple_of_three")
    translated = "".join(
        _STANDARD_CODON_TABLE[dna[index : index + 3]]
        for index in range(0, len(dna), 3)
    )
    if translated and dna[:3] in _START_CODONS[table]:
        translated = "M" + translated[1:]
    if "*" in translated[:-1]:
        raise ValueError("cds_contains_internal_stop")
    return translated[:-1] if translated.endswith("*") else translated


@lru_cache(maxsize=1)
def _load_ena_module() -> Any:
    script = (
        Path(__file__).resolve().parents[2]
        / "ena-nucleotide-search"
        / "scripts"
        / "search_ena_nucleotide.py"
    )
    if not script.is_file():
        raise RuntimeError(f"ENA nucleotide search script is unavailable: {script}")
    spec = importlib.util.spec_from_file_location(
        "aio_dna_ena_nucleotide_search_for_crossrefs", script
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("ENA nucleotide search module could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _default_fetch_embl(accession: str) -> str:
    ena = _load_ena_module()
    encoded = urllib.parse.quote(accession, safe="")
    return str(ena._http_get(f"{ena.EMBL_BASE}/{encoded}"))


def _parse_embl(text: str, requested_accession: str) -> dict[str, Any]:
    ena = _load_ena_module()
    sequence, features = ena._parse_embl_record(text, requested_accession)

    primary_accession = ""
    sequence_version: int | None = None
    accessions: list[str] = []
    title_parts: list[str] = []
    organism_parts: list[str] = []
    for line in text.splitlines():
        if line.startswith("ID"):
            match = re.match(r"^ID\s+([^;\s]+);(?:\s+SV\s+(\d+);)?", line)
            if match:
                primary_accession = match.group(1).strip()
                sequence_version = int(match.group(2)) if match.group(2) else None
        elif line.startswith("AC"):
            accessions.extend(
                item.strip()
                for item in line[5:].split(";")
                if item.strip()
            )
        elif line.startswith("DE"):
            title_parts.append(line[5:].strip())
        elif line.startswith("OS"):
            organism_parts.append(line[5:].strip())

    if not sequence:
        raise ValueError("ENA EMBL record contains no nucleotide sequence")
    requested_base = requested_accession.rsplit(".", 1)[0].upper()
    observed = {item.rsplit(".", 1)[0].upper() for item in accessions}
    if primary_accession:
        observed.add(primary_accession.rsplit(".", 1)[0].upper())
    if requested_base not in observed:
        raise ValueError("ENA returned a record for a different accession")

    stable = primary_accession or requested_accession.rsplit(".", 1)[0]
    accession_version = (
        f"{stable}.{sequence_version}"
        if sequence_version is not None
        else requested_accession
    )
    # ``_parse_embl_record`` receives the accession from the UniProt cross
    # reference list.  Those IDs are often unversioned (``M62653``), while a
    # direct ENA fetch receives the versioned accession (``M62653.1``).  If we
    # preserve the parser's feature ID verbatim, the discovery review emits
    # ``ena_nucleotide:M62653:CDS:1`` but the selected-identity retry emits
    # ``ena_nucleotide:M62653.1:CDS:1`` for the same bytes.  Bind feature IDs
    # to the verified accession version here so both routes share one stable
    # candidate identity.  The feature ordinal is the same deterministic ID
    # scheme used by the ENA search skill.
    for feature_rank, feature in enumerate(features, start=1):
        if isinstance(feature, dict):
            feature["feature_id"] = f"{accession_version}:CDS:{feature_rank}"
    return {
        "accession": stable,
        "accession_version": accession_version,
        "title": " ".join(title_parts).strip(),
        "organism": " ".join(organism_parts).strip(),
        "sequence": sequence,
        "cds_features": features,
    }


def _xref_values(entry: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
    unique: list[str] = []
    duplicates: list[dict[str, Any]] = []
    observed: set[str] = set()
    for rank, raw in enumerate(entry.get("embl_ids") or [], start=1):
        value = raw.get("id") if isinstance(raw, dict) else raw
        accession = str(value or "").strip()
        key = accession.upper()
        if not accession:
            continue
        if key in observed:
            duplicates.append({"xref_rank": rank, "accession": accession})
            continue
        observed.add(key)
        unique.append(accession)
    return unique, duplicates


def _select_uniprot_entry(
    payload: dict[str, Any], requested_accession: str
) -> dict[str, Any]:
    entries = [item for item in payload.get("results") or [] if isinstance(item, dict)]
    if requested_accession:
        selected = [
            item
            for item in entries
            if str(item.get("accession") or "").strip().upper()
            == requested_accession.strip().upper()
        ]
        if len(selected) != 1:
            raise ValueError(
                "The requested UniProt accession is not uniquely present in the search artifact"
            )
        return selected[0]
    if len(entries) != 1:
        raise ValueError(
            "Select one UniProt accession explicitly when the search artifact "
            "does not contain exactly one result"
        )
    return entries[0]


def _base_manifest(
    *,
    requested_target: str,
    max_accessions: int,
    stop_after_unique_match: bool = True,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "invalid_input",
        "requested_target": requested_target,
        "provider": "ena",
        "source_database": "EBI ENA",
        "max_accession_attempts": max_accessions,
        "uniprot_reference": None,
        "discovered_accessions": [],
        "attempted_accessions": [],
        "skipped_accessions": [],
        "skipped_accession_details": [],
        "duplicate_cross_references": [],
        "matches": [],
        "selection_status": "no_match",
        "scan_policy": {
            "stop_after_unique_match": stop_after_unique_match,
            "max_accessions": max_accessions,
        },
        "early_stop": {
            "applied": False,
            "reason": None,
            "after_xref_rank": None,
        },
        "error": None,
    }


def resolve_crossreferences(
    uniprot_payload: dict[str, Any],
    *,
    requested_target: str = "",
    uniprot_accession: str = "",
    max_accessions: int = DEFAULT_MAX_ACCESSIONS,
    stop_after_unique_match: bool = True,
    fetch_embl: Callable[[str], str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return an audit manifest and an ENA-shaped exact-match artifact."""

    payload_query = uniprot_payload.get("query") if isinstance(uniprot_payload, dict) else ""
    target = str(requested_target or payload_query or "").strip()
    manifest = _base_manifest(
        requested_target=target,
        max_accessions=max_accessions,
        stop_after_unique_match=stop_after_unique_match,
    )
    ena_result: dict[str, Any] = {
        "status": "success",
        "provider": "ena",
        "database": "ena_sequence",
        "source_database": "EBI ENA",
        "query": target,
        "requested_accessions": [],
        "exact": True,
        "total_found": 0,
        "records": [],
        "bridge_schema_version": SCHEMA_VERSION,
        "bridge_status": "invalid_input",
        "error": None,
    }

    if not isinstance(uniprot_payload, dict):
        manifest["error"] = "UniProt search input must be a JSON object"
        return manifest, ena_result
    if (
        not isinstance(max_accessions, int)
        or not 1 <= max_accessions <= MAX_ACCESSIONS_HARD_LIMIT
    ):
        manifest["error"] = (
            f"max_accessions must be between 1 and {MAX_ACCESSIONS_HARD_LIMIT}"
        )
        return manifest, ena_result
    if str(uniprot_payload.get("status") or "").lower() == "error":
        manifest["status"] = "sources_unavailable"
        manifest["error"] = "The UniProt source artifact reports an upstream failure"
        ena_result["status"] = "error"
        ena_result["bridge_status"] = "sources_unavailable"
        ena_result["error"] = manifest["error"]
        return manifest, ena_result

    try:
        entry = _select_uniprot_entry(uniprot_payload, uniprot_accession)
        canonical_protein = _canonical_protein(entry.get("sequence"))
    except ValueError as exc:
        manifest["error"] = str(exc)
        return manifest, ena_result

    reference_accession = str(entry.get("accession") or "").strip()
    manifest["uniprot_reference"] = {
        "accession": reference_accession,
        "protein_name": str(entry.get("protein_name") or "").strip(),
        "organism": str(entry.get("organism") or "").strip(),
        "sequence_length": len(canonical_protein),
        "sequence_sha256": _sha256(canonical_protein),
    }
    accessions, duplicates = _xref_values(entry)
    manifest["discovered_accessions"] = accessions
    manifest["duplicate_cross_references"] = duplicates
    bounded = accessions[:max_accessions]
    ena_result["requested_accessions"] = bounded

    skipped_by_rank: dict[int, str] = {
        rank: "max_accession_attempts_exceeded"
        for rank in range(max_accessions + 1, len(accessions) + 1)
    }

    if not accessions:
        manifest["status"] = "no_match"
        manifest["error"] = "The selected UniProt entry has no EMBL cross-references"
        ena_result["bridge_status"] = "no_match"
        return manifest, ena_result

    fetch = fetch_embl or _default_fetch_embl
    matched_records: list[dict[str, Any]] = []
    fetched_records = 0
    valid_accessions = 0

    for xref_rank, accession in enumerate(bounded, start=1):
        attempt: dict[str, Any] = {
            "xref_rank": xref_rank,
            "accession": accession,
            "status": "rejected",
            "reason": None,
            "cds_features_examined": 0,
            "feature_attempts": [],
        }
        manifest["attempted_accessions"].append(attempt)
        if not _ACCESSION_RE.fullmatch(accession):
            attempt["reason"] = "invalid_cross_reference_accession"
            continue
        valid_accessions += 1

        try:
            embl_text = fetch(accession)
            record = _parse_embl(str(embl_text or ""), accession)
        except Exception as exc:
            attempt["status"] = "unavailable"
            attempt["reason"] = "ena_exact_accession_fetch_failed"
            attempt["error_type"] = type(exc).__name__
            continue

        fetched_records += 1
        features = [
            item
            for item in record.get("cds_features") or []
            if isinstance(item, dict)
            and str(item.get("feature_type") or "").upper() == "CDS"
        ]
        attempt["cds_features_examined"] = len(features)
        matching_features: list[dict[str, Any]] = []

        for feature_rank, feature in enumerate(features, start=1):
            location = str(feature.get("location") or "").strip()
            feature_attempt: dict[str, Any] = {
                "feature_rank": feature_rank,
                "feature_id": str(
                    feature.get("feature_id")
                    or f"{record['accession_version']}:CDS:{feature_rank}"
                ),
                "location": location,
                "status": "rejected",
                "reason": None,
                "translation_table": feature.get("transl_table") or 1,
            }
            attempt["feature_attempts"].append(feature_attempt)

            if bool(feature.get("pseudo")):
                feature_attempt["reason"] = "pseudo_cds_feature"
                continue
            if bool(feature.get("partial")) or feature.get("codon_start") in {2, 3}:
                feature_attempt["reason"] = "partial_cds_feature"
                continue
            try:
                cds = extract_insdc_location(record["sequence"], location)
                translated = _translate_complete_cds(cds, feature.get("transl_table"))
            except ValueError as exc:
                feature_attempt["reason"] = str(exc)
                continue

            feature_attempt.update(
                {
                    "cds_length": len(cds),
                    "cds_sha256": _sha256(cds),
                    "translated_length": len(translated),
                    "translated_sha256": _sha256(translated),
                }
            )
            if translated != canonical_protein:
                feature_attempt["reason"] = "translation_does_not_match_uniprot"
                continue

            feature_attempt["status"] = "matched"
            feature_attempt["reason"] = "exact_translation_match"
            matched_feature = dict(feature)
            matched_feature["feature_id"] = feature_attempt["feature_id"]
            matching_features.append(matched_feature)
            manifest["matches"].append(
                {
                    "uniprot_accession": reference_accession,
                    "ena_accession": record["accession_version"],
                    "xref_rank": xref_rank,
                    "feature_id": feature_attempt["feature_id"],
                    "feature_location": location,
                    "cds_sequence": cds,
                    "cds_length": len(cds),
                    "cds_sha256": feature_attempt["cds_sha256"],
                    "translated_protein_length": len(translated),
                    "translated_protein_sha256": feature_attempt[
                        "translated_sha256"
                    ],
                }
            )

        if matching_features:
            attempt["status"] = "matched"
            attempt["reason"] = "one_or_more_exact_translation_matches"
            matched_records.append(
                {
                    "nuccore_id": record["accession_version"],
                    "accession": record["accession"],
                    "accession_version": record["accession_version"],
                    "title": record["title"]
                    or str(entry.get("protein_name") or "").strip(),
                    "description": record["title"]
                    or str(entry.get("protein_name") or "").strip(),
                    "organism": record["organism"]
                    or str(entry.get("organism") or "").strip(),
                    "sequence": record["sequence"],
                    "sequence_length": len(record["sequence"]),
                    "source_sequence_type": "nucleotide",
                    "record_role": "whole_record",
                    "source_database": "EBI ENA",
                    "cds_features": matching_features,
                    "feature_annotation_source": "ENA EMBL; exact UniProt translation bridge",
                    "crossref_bridge_uniprot_accession": reference_accession,
                    "crossref_bridge_protein_sha256": _sha256(canonical_protein),
                }
            )

            # Default interactive use needs one traceable DNA source, not a
            # scan of every historical cross-reference.  Stop only when this
            # accession contributed exactly one match and no earlier match
            # exists.  If the record itself exposes multiple matching CDS
            # features, ambiguity is already known and the bounded scan must
            # continue so that evidence is not discarded.
            if (
                stop_after_unique_match
                and len(matching_features) == 1
                and len(manifest["matches"]) == 1
            ):
                for skipped_rank in range(xref_rank + 1, len(bounded) + 1):
                    skipped_by_rank[skipped_rank] = (
                        "early_stop_after_unique_exact_match"
                    )
                manifest["early_stop"] = {
                    "applied": bool(xref_rank < len(bounded)),
                    "reason": (
                        "unique_exact_translation_match"
                        if xref_rank < len(bounded)
                        else None
                    ),
                    "after_xref_rank": (
                        xref_rank if xref_rank < len(bounded) else None
                    ),
                }
                if xref_rank < len(bounded):
                    break
        elif not features:
            attempt["reason"] = "ena_record_contains_no_cds_features"
        else:
            attempt["reason"] = "no_cds_translation_matches_uniprot"

    manifest["skipped_accession_details"] = [
        {
            "xref_rank": rank,
            "accession": accessions[rank - 1],
            "reason": skipped_by_rank[rank],
        }
        for rank in sorted(skipped_by_rank)
    ]
    manifest["skipped_accessions"] = [
        item["accession"] for item in manifest["skipped_accession_details"]
    ]

    if manifest["matches"]:
        manifest["status"] = "matched"
        manifest["selection_status"] = (
            "unique_match" if len(manifest["matches"]) == 1 else "multiple_exact_matches"
        )
        manifest["error"] = None
        ena_result["bridge_status"] = "matched"
    elif valid_accessions > 0 and fetched_records == 0:
        manifest["status"] = "sources_unavailable"
        manifest["error"] = "No exact ENA accession could be retrieved"
        ena_result["status"] = "error"
        ena_result["bridge_status"] = "sources_unavailable"
        ena_result["error"] = manifest["error"]
    elif valid_accessions == 0:
        manifest["status"] = "invalid_input"
        manifest["error"] = "No valid EMBL cross-reference accession was supplied"
        ena_result["bridge_status"] = "invalid_input"
    else:
        manifest["status"] = "no_match"
        manifest["error"] = "No annotated CDS translated exactly to the UniProt protein"
        ena_result["bridge_status"] = "no_match"

    ena_result["records"] = matched_records
    ena_result["total_found"] = len(matched_records)
    return manifest, ena_result


def _atomic_write_json(path: str, payload: dict[str, Any]) -> None:
    target = os.path.abspath(path)
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{os.path.basename(target)}.", suffix=".tmp", dir=parent
    )
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _default_ena_output(manifest_path: str) -> str:
    path = Path(manifest_path)
    return str(path.with_name(f"{path.stem}_ena_results.json"))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify UniProt EMBL cross-references against exact ENA CDS translations"
    )
    parser.add_argument("--uniprot-results", required=True)
    parser.add_argument("--requested-target", default="")
    parser.add_argument("--uniprot-accession", default="")
    parser.add_argument(
        "--max-accessions", type=int, default=DEFAULT_MAX_ACCESSIONS
    )
    output_group = parser.add_mutually_exclusive_group(required=True)
    output_group.add_argument(
        "--output-manifest",
        help="Audit manifest JSON path",
    )
    output_group.add_argument(
        "--output",
        help="Compatibility alias for --output-manifest",
    )
    parser.add_argument(
        "--output-ena-results",
        default="",
        help="ENA-shaped matched-record output; defaults beside the manifest",
    )
    parser.add_argument(
        "--scan-all-accessions",
        action="store_true",
        help=(
            "Evaluate the full bounded cross-reference set even after one exact "
            "match; use when retaining all source-ambiguity evidence is required"
        ),
    )
    args = parser.parse_args()
    manifest_output = args.output_manifest or args.output

    try:
        with open(args.uniprot_results, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        manifest = _base_manifest(
            requested_target=str(args.requested_target or "").strip(),
            max_accessions=args.max_accessions,
            stop_after_unique_match=not args.scan_all_accessions,
        )
        manifest["error"] = f"Unable to read UniProt search artifact: {type(exc).__name__}"
        ena_result = {
            "status": "error",
            "provider": "ena",
            "database": "ena_sequence",
            "records": [],
            "bridge_schema_version": SCHEMA_VERSION,
            "bridge_status": "invalid_input",
            "error": manifest["error"],
        }
    else:
        manifest, ena_result = resolve_crossreferences(
            payload,
            requested_target=args.requested_target,
            uniprot_accession=args.uniprot_accession,
            max_accessions=args.max_accessions,
            stop_after_unique_match=not args.scan_all_accessions,
        )

    ena_output = args.output_ena_results or _default_ena_output(manifest_output)
    _atomic_write_json(manifest_output, manifest)
    _atomic_write_json(ena_output, ena_result)
    summary = {
        "status": manifest["status"],
        "summary": (
            f"Evaluated {len(manifest['attempted_accessions'])} exact ENA accessions; "
            f"found {len(manifest['matches'])} exact CDS translation matches"
        ),
        "output_files": {"manifest": manifest_output, "ena_results": ena_output},
        "metrics": {
            "cross_references_discovered": len(manifest["discovered_accessions"]),
            "accessions_attempted": len(manifest["attempted_accessions"]),
            "accessions_skipped": len(manifest["skipped_accessions"]),
            "exact_cds_matches": len(manifest["matches"]),
            "early_stop_applied": manifest["early_stop"]["applied"],
        },
        "error": manifest["error"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if manifest["status"] == "invalid_input":
        return 2
    if manifest["status"] == "sources_unavailable":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
