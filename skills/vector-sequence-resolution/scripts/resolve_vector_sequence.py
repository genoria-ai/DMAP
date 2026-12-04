#!/usr/bin/env python3
"""Resolve one exact, provenance-bound cloning-vector sequence.

The resolver deliberately separates sequence evidence from cloning-junction
design.  It accepts only explicit files/artifacts, exact accessions, saved
provider responses, and configured catalogs.  It never maps a free-text vector
name to hard-coded bases.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable


RESOLVED_SCHEMA = "resolved_vector.v1"
CANDIDATES_SCHEMA = "vector_candidates.v1"
REVIEW_SCHEMA = "vector_selection_review.v1"
SOURCE_DECISION_SCHEMA = "vector_source_decision.v1"
CATALOG_SCHEMA = "vector_sequence_catalog.v1"
RECOMMENDATION_CATALOG_SCHEMA = "vector_recommendation_catalog.v1"
USER_AGENT = "AIO-DNA/1.0 (vector-sequence-resolution)"
ENA_EMBL_BASE = "https://www.ebi.ac.uk/ena/browser/api/embl"
ENA_EBI_SEARCH = "https://www.ebi.ac.uk/ebisearch/ws/rest/embl"
ENA_ALLOWED_HOST = "www.ebi.ac.uk"
MAX_PROVIDER_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_NAME_SEARCH_RESPONSE_BYTES = 1024 * 1024
MAX_NAME_SEARCH_METADATA_RESULTS = 25
MAX_NAME_SEARCH_RECORD_FETCHES = 5
MAX_NAME_QUERY_CHARS = 200
MAX_NAME_SEARCH_TIMEOUT_SECONDS = 10
SNAPGENE_ALLOWED_HOST = "www.snapgene.com"
SNAPGENE_DETAIL_PATH_PREFIX = "/plasmids/"
SNAPGENE_DOWNLOAD_PATH = "/local/fetch.php"
MAX_SNAPGENE_DETAIL_BYTES = 1024 * 1024
MAX_SNAPGENE_FILE_BYTES = 16 * 1024 * 1024
MAX_SNAPGENE_TIMEOUT_SECONDS = 15
DEFAULT_OFFICIAL_PROVIDER_CATALOG = (
    Path(__file__).resolve().parents[2]
    / "vector-recommendation"
    / "catalogs"
    / "e_coli_protein_expression_vectors.v1.json"
)
_INPUT_CONTRACT_PATH = (
    Path(__file__).resolve().parent.parent
    / "contracts"
    / "vector_source_input.v1.json"
)
_INPUT_CONTRACT_RELATIVE_PATH = (
    "skills/vector-sequence-resolution/contracts/vector_source_input.v1.json"
)
_INPUT_CONTRACT_ID = "vector-sequence-resolution.vector-source-input.v1"
_SELECTION_CONTRACT_PATH = (
    Path(__file__).resolve().parent.parent
    / "contracts"
    / "vector_selection_review.v1.json"
)
_SELECTION_CONTRACT_RELATIVE_PATH = (
    "skills/vector-sequence-resolution/contracts/vector_selection_review.v1.json"
)
_SELECTION_CONTRACT_ID = (
    "vector-sequence-resolution.vector-selection-review.v1"
)
ENA_ALLOWED_PATH_PREFIXES = (
    "/ena/browser/api/embl/",
    "/ebisearch/ws/rest/embl",
)
DNA_ALPHABET = set("ACGT")
IUPAC_DNA_ALPHABET = set("ACGTRYSWKMBDHVN")
ACCESSION_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.\d+)?$")
VECTOR_ARTIFACT_ROLES = {
    "resolved_vector",
    "vector_sequence",
    "vector_reference",
    "reference_vector",
}
SOURCE_PRIORITY = {
    "explicit_vector_file": 0,
    "workspace_resolved_vector": 1,
    "workspace_sequence_artifact": 2,
    "catalog_record": 3,
    "official_provider_catalog": 4,
    "provider_response": 5,
    "ena_name_search": 6,
    "exact_insdc_accession": 7,
}


def _input_contract_binding(interaction_id: str) -> dict[str, str]:
    content = _INPUT_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _INPUT_CONTRACT_ID
        or payload.get("owner_skill") != "vector-sequence-resolution"
        or interaction_id not in (payload.get("interactions") or {})
    ):
        raise ValueError("vector_source_input_contract_invalid")
    return {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _INPUT_CONTRACT_ID,
        "interaction_id": interaction_id,
        "owner_skill": "vector-sequence-resolution",
        "path": _INPUT_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }


def _input_contract_interaction(
    interaction_id: str,
) -> tuple[dict[str, Any], dict[str, str]]:
    payload = json.loads(_INPUT_CONTRACT_PATH.read_text(encoding="utf-8"))
    interaction = (payload.get("interactions") or {}).get(interaction_id)
    if (
        not isinstance(interaction, dict)
        or interaction.get("kind") != "input"
        or not isinstance(interaction.get("actions"), list)
        or not interaction["actions"]
    ):
        raise ValueError("vector_source_input_contract_invalid")
    return (
        json.loads(json.dumps(interaction)),
        _input_contract_binding(interaction_id),
    )


def _selection_contract_interaction() -> tuple[dict[str, Any], dict[str, str]]:
    """Load the exact selectable-table interaction owned by this Skill."""

    content = _SELECTION_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    interaction = (
        (payload.get("interactions") or {}).get("exact_vector_selection")
        if isinstance(payload, dict)
        else None
    )
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _SELECTION_CONTRACT_ID
        or payload.get("owner_skill") != "vector-sequence-resolution"
        or not isinstance(interaction, dict)
        or interaction.get("kind") != "selection"
        or interaction.get("review_type") != "vector_selection"
    ):
        raise ValueError("vector_selection_review_contract_invalid")
    binding = {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _SELECTION_CONTRACT_ID,
        "interaction_id": "exact_vector_selection",
        "owner_skill": "vector-sequence-resolution",
        "path": _SELECTION_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }
    return json.loads(json.dumps(interaction)), binding


class SourceError(RuntimeError):
    """A source is invalid, but independent sources may still resolve the record."""

    def __init__(self, message: str, *, error_type: str = "invalid_source") -> None:
        super().__init__(message)
        self.error_type = error_type


class ProviderFetchError(RuntimeError):
    """Structured failure from the bounded exact-accession provider fetch."""

    def __init__(
        self,
        message: str,
        *,
        error_type: str,
        unavailable: bool,
        attempts: int,
        endpoint: str,
        request_kind: str = "exact_accession",
        provider: str = "ena",
        database: str = "INSDC",
        status: str | None = None,
        prior_attempts: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.unavailable = unavailable
        self.attempts = attempts
        self.endpoint = endpoint
        self.request_kind = request_kind
        self.provider = provider
        self.database = database
        self.status = status
        self.prior_attempts = list(prior_attempts or [])

    def payload(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "database": self.database,
            "request_kind": self.request_kind,
            "endpoint": self.endpoint,
            "status": self.status or ("unavailable" if self.unavailable else "no_match"),
            "error_type": self.error_type,
            "attempts": self.attempts,
            "retryable": bool(self.unavailable),
        }


class SourceDecisionError(ValueError):
    """The resolved record cannot authorize the explicit-upload design route."""


def _sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _sha256_sequence(value: str) -> str:
    return _sha256_bytes(value.encode("ascii"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _payload_sha256(payload: dict[str, Any]) -> str:
    stable = {
        key: value
        for key, value in payload.items()
        if key not in {"artifact", "output_artifacts"}
    }
    canonical = json.dumps(
        stable,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _reverse_complement(sequence: str) -> str:
    return sequence.translate(str.maketrans("ACGT", "TGCA"))[::-1]


def _minimal_rotation(sequence: str) -> str:
    """Return the lexicographically minimal rotation using Booth's algorithm."""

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
            left = left + offset + 1
            if left <= right:
                left = right + 1
        else:
            right = right + offset + 1
            if right <= left:
                right = left + 1
        offset = 0
    start = min(left, right)
    return doubled[start : start + length]


def _canonical_circular_sequence(sequence: str) -> str:
    """Canonicalize a circular molecule across origin and strand choices."""

    forward = _minimal_rotation(sequence)
    reverse = _minimal_rotation(_reverse_complement(sequence))
    return min(forward, reverse)


def _atomic_write(path: Path, content: str) -> None:
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _wrap_fasta(sequence: str, width: int = 80) -> str:
    return "\n".join(sequence[index : index + width] for index in range(0, len(sequence), width))


def _normal_text(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _description_tokens(value: Any) -> list[str]:
    return re.findall(r"[a-z0-9]+", _normal_text(value))


def _descriptions_match_exactly(left: Any, right: Any) -> bool:
    return _normal_text(left).rstrip(".") == _normal_text(right).rstrip(".")


def _description_declares_incomplete_scope(value: Any) -> bool:
    """Recognize explicit INSDC descriptions of subrecords, not target names."""

    description = _normal_text(value)
    if not description:
        return False
    if re.search(r"\bpartial(?:\s+(?:dna|cds|coding|nucleotide))?\s+sequence\b", description):
        return True
    if re.search(r"\b(?:polylinker|multiple[- ]cloning site|polycloning region)\b", description):
        return True
    if re.search(r"\b(?:oligonucleotide|primer dna)\b", description):
        return True
    return bool(re.search(r"\bsequence fragment\b", description))


def _description_declares_complete_scope(value: Any) -> bool:
    description = _normal_text(value)
    return bool(
        re.search(
            r"\bcomplete(?:\s+(?:dna|nucleotide|plasmid))?\s+(?:sequence|genome)\b",
            description,
        )
    )


def _name_hit_rank(hit: dict[str, Any], *, requested_name: str) -> tuple[Any, ...]:
    """Rank generic complete-vector evidence without target-specific mappings."""

    description = str(hit.get("description") or "")
    description_tokens = _description_tokens(description)
    requested_tokens = _description_tokens(requested_name)
    generic_tokens = {
        "cloning",
        "complete",
        "dna",
        "genome",
        "of",
        "plasmid",
        "sequence",
        "the",
        "vector",
    }
    residual = [token for token in description_tokens if token not in generic_tokens]
    requested_residual = [token for token in requested_tokens if token not in generic_tokens]
    extra_tokens = max(0, len(residual) - len(requested_residual))
    return (
        1 if _description_declares_incomplete_scope(description) else 0,
        0 if _descriptions_match_exactly(description, requested_name) else 1,
        0 if _description_declares_complete_scope(description) else 1,
        0 if residual == requested_residual and requested_residual else 1,
        extra_tokens,
        len(description_tokens),
        _normal_accession(hit.get("accession")),
    )


def _normal_accession(value: Any) -> str:
    return str(value or "").strip().upper()


def _accession_matches(actual: str, requested: str) -> bool:
    actual = _normal_accession(actual)
    requested = _normal_accession(requested)
    if not actual or not requested:
        return False
    if "." in requested:
        return actual == requested
    return actual.split(".", 1)[0] == requested


def _topology(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in {"circular", "linear"} else "unknown"


def _normalize_sequence(value: Any) -> tuple[str, list[str], list[str]]:
    sequence = re.sub(r"\s+", "", str(value or "")).upper()
    invalid = sorted(set(sequence) - IUPAC_DNA_ALPHABET)
    ambiguous = sorted(set(sequence) - DNA_ALPHABET - set(invalid))
    return sequence, invalid, ambiguous


def _candidate(
    *,
    record_id: str,
    name: str,
    sequence: Any,
    accession: str | None,
    aliases: Iterable[str] = (),
    topology: str = "unknown",
    source_format: str,
    source_path: str,
    source_file_sha256: str,
    feature_summary: list[dict[str, Any]] | None = None,
    provenance: dict[str, Any],
    selection_method: str,
    full_record: bool = True,
    partial: bool = False,
    forced_exclusion_reason: str | None = None,
) -> dict[str, Any]:
    normalized, invalid, ambiguous = _normalize_sequence(sequence)
    exclusion_reason = forced_exclusion_reason
    if not exclusion_reason and not normalized:
        exclusion_reason = "sequence_missing"
    if not exclusion_reason and invalid:
        exclusion_reason = "invalid_dna_characters"
    if not exclusion_reason and ambiguous:
        exclusion_reason = "ambiguous_bases_prevent_exact_junction_design"
    if not exclusion_reason and not full_record:
        exclusion_reason = "provider_record_is_not_full_length_vector_sequence"
    if not exclusion_reason and partial:
        exclusion_reason = "provider_record_is_partial"

    accession_value = str(accession or "").strip() or None
    names = [str(item).strip() for item in aliases if str(item or "").strip()]
    normalized_topology = _topology(topology)
    canonical_circular_sha256 = (
        _sha256_sequence(_canonical_circular_sequence(normalized))
        if normalized
        and not invalid
        and not ambiguous
        and normalized_topology == "circular"
        else None
    )
    return {
        "candidate_id": None,
        "id": str(record_id or accession_value or name or "vector").strip(),
        "name": str(name or record_id or accession_value or "vector").strip(),
        "accession": accession_value,
        "aliases": list(dict.fromkeys(names)),
        "sequence": normalized,
        "length_bp": len(normalized),
        "topology": normalized_topology,
        "source_format": source_format,
        "source_path": source_path,
        "source_file_sha256": source_file_sha256,
        "sequence_sha256": _sha256_sequence(normalized) if normalized and not invalid else None,
        "canonical_circular_sha256": canonical_circular_sha256,
        "feature_summary": list(feature_summary or [])[:100],
        "full_record": bool(full_record),
        "partial": bool(partial),
        "eligible": exclusion_reason is None,
        "exclusion_reason": exclusion_reason,
        "ambiguous_symbols": ambiguous,
        "invalid_symbols": invalid,
        "selection_method": selection_method,
        "provenance": provenance,
        "match": {"kind": "unassessed", "matched_alias": None},
        "required_confirmations": [],
    }


def _decode_text(data: bytes, *, label: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return data.decode("ascii")
        except UnicodeDecodeError as exc:
            raise SourceError(
                f"{label} is not a UTF-8/ASCII FASTA, GenBank, or JSON file",
                error_type="unsupported_binary_format",
            ) from exc


def _parse_fasta(path: Path, *, selection_method: str, topology: str) -> dict[str, Any]:
    text = _decode_text(path.read_bytes(), label=str(path))
    records: list[tuple[str, list[str]]] = []
    header: str | None = None
    sequence: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(">"):
            if header is not None:
                records.append((header, sequence))
            header = line[1:].strip()
            sequence = []
        else:
            if header is None:
                raise SourceError("FASTA sequence appears before the first header")
            sequence.append(line)
    if header is not None:
        records.append((header, sequence))
    if len(records) != 1:
        raise SourceError(
            f"Vector FASTA must contain exactly one record; found {len(records)}",
            error_type="multi_record_vector_file",
        )
    full_header, chunks = records[0]
    if not full_header:
        raise SourceError("Vector FASTA contains an empty record header")
    record_id = full_header.split()[0] if full_header.split() else path.stem
    return _candidate(
        record_id=record_id,
        name=record_id,
        aliases=[full_header] if full_header != record_id else [],
        accession=None,
        sequence="".join(chunks),
        topology=topology,
        source_format="fasta",
        source_path=str(path.resolve()),
        source_file_sha256=_sha256_file(path),
        provenance={
            "provider": "uploaded_file" if selection_method == "explicit_vector_file" else "workspace",
            "provider_record_id": record_id,
        },
        selection_method=selection_method,
    )


def _genbank_features(lines: list[str]) -> list[dict[str, Any]]:
    features: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in lines:
        match = re.match(r"^\s{5}(\S+)\s+(.+?)\s*$", line)
        if match:
            current = {"type": match.group(1), "location": match.group(2), "label": match.group(1)}
            features.append(current)
            continue
        qualifier = re.match(r'^\s+/([^=]+)="?(.+?)"?\s*$', line)
        if qualifier and current is not None:
            key = qualifier.group(1)
            value = qualifier.group(2).rstrip('"')
            if key in {"label", "gene", "product", "note"} and current.get("label") == current.get("type"):
                current["label"] = value[:240]
    return features[:100]


def _parse_genbank(path: Path, *, selection_method: str, topology_override: str) -> dict[str, Any]:
    text = _decode_text(path.read_bytes(), label=str(path))
    terminators = sum(1 for line in text.splitlines() if line.strip() == "//")
    if terminators != 1:
        raise SourceError(
            f"Vector GenBank must contain exactly one record; found {terminators}",
            error_type="multi_record_vector_file",
        )
    lines = text.splitlines()
    locus_line = next((line for line in lines if line.startswith("LOCUS")), "")
    if not locus_line:
        raise SourceError("GenBank record is missing LOCUS")
    locus_parts = locus_line.split()
    record_id = locus_parts[1] if len(locus_parts) > 1 else path.stem
    expected_length_match = re.match(r"^LOCUS\s+\S+\s+(\d+)\s+bp\b", locus_line, re.IGNORECASE)
    expected_length = int(expected_length_match.group(1)) if expected_length_match else None
    locus_topology = next((part.lower() for part in locus_parts if part.lower() in {"linear", "circular"}), "unknown")
    topology = topology_override if topology_override != "unknown" else locus_topology
    accession = ""
    version = ""
    definition: list[str] = []
    in_definition = False
    feature_lines: list[str] = []
    in_features = False
    in_origin = False
    sequence_chunks: list[str] = []
    for line in lines:
        if line.startswith("DEFINITION"):
            definition = [line[12:].strip()]
            in_definition = True
            continue
        if in_definition and line.startswith("            "):
            definition.append(line.strip())
            continue
        in_definition = False
        if line.startswith("ACCESSION"):
            parts = line.split()
            accession = parts[1] if len(parts) > 1 else ""
        elif line.startswith("VERSION"):
            parts = line.split()
            version = parts[1] if len(parts) > 1 else ""
        elif line.startswith("FEATURES"):
            in_features = True
            in_origin = False
        elif line.startswith("ORIGIN"):
            in_features = False
            in_origin = True
        elif line.strip() == "//":
            in_origin = False
        elif in_features:
            feature_lines.append(line)
        elif in_origin:
            sequence_chunks.append(re.sub(r"[0-9\s]", "", line))
    sequence = "".join(sequence_chunks)
    if not sequence:
        raise SourceError("GenBank record has no ORIGIN sequence")
    normalized_sequence, _, _ = _normalize_sequence(sequence)
    if expected_length is not None and len(normalized_sequence) != expected_length:
        raise SourceError(
            "GenBank LOCUS length does not match the ORIGIN sequence",
            error_type="record_length_mismatch",
        )
    display_name = " ".join(item for item in definition if item).rstrip(".") or record_id
    aliases = [record_id]
    if accession:
        aliases.append(accession)
    return _candidate(
        record_id=version or accession or record_id,
        name=display_name,
        accession=version or accession or None,
        aliases=aliases,
        sequence=sequence,
        topology=topology,
        source_format="genbank",
        source_path=str(path.resolve()),
        source_file_sha256=_sha256_file(path),
        feature_summary=_genbank_features(feature_lines),
        provenance={
            "provider": "uploaded_file" if selection_method == "explicit_vector_file" else "workspace",
            "provider_record_id": version or accession or record_id,
        },
        selection_method=selection_method,
    )


def _parse_snapgene(
    path: Path,
    *,
    selection_method: str,
    topology_override: str,
) -> dict[str, Any]:
    """Parse one binary SnapGene record through the installed Biopython adapter."""

    try:
        from Bio import SeqIO
    except ImportError as exc:
        raise SourceError(
            "SnapGene input requires the Biopython SnapGene parser installed in the sandbox",
            error_type="missing_snapgene_parser",
        ) from exc

    try:
        record = SeqIO.read(str(path), "snapgene")
    except Exception as exc:
        raise SourceError(
            f"SnapGene vector record could not be parsed: {exc}",
            error_type="invalid_snapgene_record",
        ) from exc

    record_id = str(record.id or "").strip()
    if not record_id or record_id.casefold() == "<unknown id>":
        record_id = path.stem
    record_name = str(record.name or "").strip()
    if not record_name or record_name.casefold() == "<unknown name>":
        record_name = record_id
    topology = (
        topology_override
        if topology_override != "unknown"
        else _topology(record.annotations.get("topology"))
    )
    features: list[dict[str, Any]] = []
    for feature in record.features:
        qualifiers = feature.qualifiers or {}
        raw_label = (
            qualifiers.get("label")
            or qualifiers.get("gene")
            or qualifiers.get("product")
            or qualifiers.get("note")
            or [feature.type]
        )
        label = raw_label[0] if isinstance(raw_label, list) else raw_label
        feature_payload: dict[str, Any] = {
            "type": str(feature.type),
            "label": str(label)[:240],
            "location": str(feature.location),
            "start": None,
            "end": None,
            "strand": None,
        }
        location = feature.location
        try:
            feature_payload["start"] = int(location.start)
            feature_payload["end"] = int(location.end)
        except (AttributeError, TypeError, ValueError):
            pass
        strand = getattr(location, "strand", None)
        if strand in {-1, 0, 1}:
            feature_payload["strand"] = int(strand)
        features.append(feature_payload)

    return _candidate(
        record_id=record_id,
        name=record_name,
        accession=None,
        aliases=[],
        sequence=str(record.seq),
        topology=topology,
        source_format="snapgene",
        source_path=str(path.resolve()),
        source_file_sha256=_sha256_file(path),
        feature_summary=features,
        provenance={
            "provider": (
                "uploaded_file"
                if selection_method == "explicit_vector_file"
                else "workspace"
            ),
            "provider_record_id": record_id,
            "parser": "biopython_snapgene",
        },
        selection_method=selection_method,
    )


def _parse_snapgene_bytes(
    raw: bytes,
    *,
    selection_method: str,
    topology_override: str = "unknown",
) -> dict[str, Any]:
    """Parse a bounded provider response without retaining a transient file."""

    descriptor, temporary = tempfile.mkstemp(prefix="aio-snapgene-", suffix=".dna")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        return _parse_snapgene(
            Path(temporary),
            selection_method=selection_method,
            topology_override=topology_override,
        )
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _parse_sequence_file(path: Path, *, selection_method: str, topology: str) -> dict[str, Any]:
    if not path.is_file():
        raise SourceError(f"Sequence file does not exist: {path}", error_type="file_not_found")
    suffix = path.suffix.lower()
    if suffix == ".dna":
        return _parse_snapgene(
            path,
            selection_method=selection_method,
            topology_override=topology,
        )
    if suffix in {".gb", ".gbk", ".genbank"}:
        return _parse_genbank(path, selection_method=selection_method, topology_override=topology)
    if suffix in {".fa", ".fasta", ".fna", ".fas"}:
        return _parse_fasta(path, selection_method=selection_method, topology=topology)
    prefix = path.read_bytes()[:64].lstrip()
    if prefix.startswith(b">"):
        return _parse_fasta(path, selection_method=selection_method, topology=topology)
    if prefix.startswith(b"LOCUS"):
        return _parse_genbank(path, selection_method=selection_method, topology_override=topology)
    raise SourceError(
        f"Unsupported vector file format: {path.suffix or '<none>'}",
        error_type="unsupported_sequence_format",
    )


def _record_full_scope(record: dict[str, Any]) -> bool:
    role = _normal_text(record.get("record_role") or record.get("sequence_scope"))
    return role in {"", "whole_record", "full_record", "vector_record", "complete_record"}


def _candidate_from_mapping(
    record: dict[str, Any],
    *,
    source_path: Path,
    source_sha256: str,
    provider: str,
    database: str | None,
    selection_method: str,
    source_format: str = "provider_json",
) -> dict[str, Any]:
    accession = record.get("accession") or record.get("primary_accession")
    record_id = record.get("id") or record.get("record_id") or accession or record.get("name") or "vector"
    name = record.get("name") or record.get("title") or record.get("description") or record_id
    aliases_value = record.get("aliases") or []
    aliases = aliases_value if isinstance(aliases_value, list) else [aliases_value]
    sequence = record.get("sequence") or record.get("full_sequence") or ""
    provenance = dict(record.get("provenance") or {})
    provenance.update(
        {
            "provider": provenance.get("provider") or provider,
            "database": provenance.get("database") or database,
            "provider_record_id": provenance.get("provider_record_id") or accession or record_id,
            "provider_response_path": str(source_path.resolve()),
            "provider_response_sha256": source_sha256,
        }
    )
    forced_exclusion = record.get("exclusion_reason") if record.get("eligible") is False else None
    declared_length = record.get("sequence_length") or record.get("length_bp") or record.get("length")
    normalized_sequence, _, _ = _normalize_sequence(sequence)
    if declared_length not in {None, ""}:
        try:
            if int(declared_length) != len(normalized_sequence):
                forced_exclusion = "provider_declared_length_mismatch"
        except (TypeError, ValueError):
            forced_exclusion = "provider_declared_length_invalid"
    return _candidate(
        record_id=str(record_id),
        name=str(name),
        accession=str(accession) if accession else None,
        aliases=[str(item) for item in aliases],
        sequence=sequence,
        topology=str(record.get("topology") or "unknown"),
        source_format=str(record.get("source_format") or source_format),
        source_path=str(record.get("source_path") or source_path.resolve()),
        source_file_sha256=str(record.get("source_file_sha256") or source_sha256),
        feature_summary=record.get("feature_summary") or record.get("features") or [],
        provenance=provenance,
        selection_method=selection_method,
        full_record=_record_full_scope(record),
        partial=bool(record.get("partial") or record.get("is_partial")),
        forced_exclusion_reason=forced_exclusion,
    )


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SourceError(f"Invalid JSON source: {path}", error_type="invalid_json") from exc
    if not isinstance(payload, dict):
        raise SourceError(f"JSON source must be an object: {path}", error_type="invalid_json")
    return payload


def _provider_response_candidates(path: Path, *, selection_method: str = "provider_response") -> list[dict[str, Any]]:
    payload = _read_json(path)
    records = payload.get("records")
    if records is None:
        records = payload.get("candidates")
    if not isinstance(records, list):
        raise SourceError("Provider response must contain a records or candidates array")
    source_sha = _sha256_file(path)
    provider = str(payload.get("provider") or payload.get("source") or "saved_provider_response")
    database = str(payload.get("database") or payload.get("source_database") or "") or None
    candidates: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        candidates.append(
            _candidate_from_mapping(
                record,
                source_path=path,
                source_sha256=source_sha,
                provider=provider,
                database=database,
                selection_method=selection_method,
            )
        )
    return candidates


def _manifest_artifacts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    artifacts: list[dict[str, Any]] = []
    for key in ("artifact", "artifacts", "output_artifacts"):
        value = payload.get(key)
        if isinstance(value, dict):
            if "path" in value:
                artifacts.append(value)
            else:
                artifacts.extend(item for item in value.values() if isinstance(item, dict) and "path" in item)
        elif isinstance(value, list):
            artifacts.extend(item for item in value if isinstance(item, dict))
    return artifacts


def _workspace_candidates(path: Path, *, topology: str, visited: set[Path] | None = None) -> list[dict[str, Any]]:
    resolved_path = path.expanduser().resolve()
    visited = visited or set()
    if resolved_path in visited:
        raise SourceError(f"Workspace artifact cycle detected at {resolved_path}")
    visited.add(resolved_path)
    if resolved_path.suffix.lower() != ".json":
        return [
            _parse_sequence_file(
                resolved_path,
                selection_method="workspace_sequence_artifact",
                topology=topology,
            )
        ]
    payload = _read_json(resolved_path)
    schema = payload.get("schema_version")
    source_sha = _sha256_file(resolved_path)
    if schema == RESOLVED_SCHEMA:
        selected = payload.get("selected_record")
        if payload.get("status") != "success" or not isinstance(selected, dict):
            raise SourceError("Workspace resolved_vector artifact is not successful")
        candidate = _candidate_from_mapping(
            selected,
            source_path=resolved_path,
            source_sha256=source_sha,
            provider="workspace_resolved_vector",
            database=None,
            selection_method="workspace_resolved_vector",
            source_format=str(selected.get("source_format") or "resolved_vector_json"),
        )
        declared_hash = selected.get("sequence_sha256")
        if declared_hash and declared_hash != candidate.get("sequence_sha256"):
            candidate["eligible"] = False
            candidate["exclusion_reason"] = "workspace_sequence_sha256_mismatch"
        candidate["provenance"]["upstream_resolved_vector_path"] = str(resolved_path)
        candidate["provenance"]["upstream_resolved_vector_sha256"] = source_sha
        return [candidate]
    if schema == CANDIDATES_SCHEMA:
        return _provider_response_candidates(resolved_path, selection_method="workspace_resolved_vector")

    candidates: list[dict[str, Any]] = []
    declarations = [
        item
        for item in _manifest_artifacts(payload)
        if str(item.get("role") or item.get("type") or "") in VECTOR_ARTIFACT_ROLES
    ]
    if not declarations:
        raise SourceError(
            "Workspace JSON does not declare a resolved/vector-sequence artifact",
            error_type="unsupported_workspace_artifact",
        )
    for declaration in declarations:
        artifact_path = Path(str(declaration.get("path") or ""))
        if not artifact_path.is_absolute():
            artifact_path = resolved_path.parent / artifact_path
        artifact_path = artifact_path.resolve()
        if not artifact_path.is_file():
            raise SourceError(f"Declared workspace vector artifact does not exist: {artifact_path}")
        declared_sha = declaration.get("sha256")
        if declared_sha and declared_sha != _sha256_file(artifact_path):
            raise SourceError(
                f"Declared workspace vector artifact SHA-256 does not match: {artifact_path}",
                error_type="artifact_sha256_mismatch",
            )
        candidates.extend(_workspace_candidates(artifact_path, topology=topology, visited=visited))
    return candidates


def _catalog_candidates(path: Path, *, requested_name: str, accession: str) -> list[dict[str, Any]]:
    payload = _read_json(path)
    if payload.get("schema_version") != CATALOG_SCHEMA:
        raise SourceError(f"Catalog schema_version must be {CATALOG_SCHEMA}")
    records = payload.get("records")
    if not isinstance(records, list):
        raise SourceError("Catalog records must be an array")
    catalog_sha = _sha256_file(path)
    results: list[dict[str, Any]] = []
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            continue
        aliases_value = record.get("aliases") or []
        aliases = aliases_value if isinstance(aliases_value, list) else [aliases_value]
        searchable = [record.get("id"), record.get("name"), record.get("accession"), *aliases]
        name_match = bool(requested_name) and any(
            _normal_text(item) == _normal_text(requested_name) for item in searchable if item
        )
        accession_match = bool(accession) and _accession_matches(str(record.get("accession") or ""), accession)
        if (requested_name or accession) and not (name_match or accession_match):
            continue
        source = dict(record.get("source") or {})
        source.update(
            {
                "provider": source.get("provider") or "configured_local_catalog",
                "catalog_path": str(path.resolve()),
                "catalog_sha256": catalog_sha,
                "catalog_record_index": index,
            }
        )
        candidate: dict[str, Any]
        if record.get("sequence_file"):
            sequence_path = Path(str(record["sequence_file"]))
            if not sequence_path.is_absolute():
                sequence_path = path.parent / sequence_path
            candidate = _parse_sequence_file(
                sequence_path.resolve(),
                selection_method="catalog_record",
                topology=_topology(record.get("topology")),
            )
            candidate.update(
                {
                    "id": str(record.get("id") or candidate["id"]),
                    "name": str(record.get("name") or candidate["name"]),
                    "accession": str(record.get("accession") or candidate.get("accession") or "") or None,
                    "aliases": list(dict.fromkeys([*(candidate.get("aliases") or []), *[str(item) for item in aliases]])),
                    "selection_method": "catalog_record",
                    "provenance": source,
                }
            )
        else:
            candidate = _candidate(
                record_id=str(record.get("id") or record.get("accession") or record.get("name") or f"catalog-{index}"),
                name=str(record.get("name") or record.get("id") or record.get("accession") or f"catalog-{index}"),
                accession=str(record.get("accession") or "") or None,
                aliases=[str(item) for item in aliases],
                sequence=record.get("sequence") or "",
                topology=str(record.get("topology") or "unknown"),
                source_format="catalog_inline",
                source_path=str(path.resolve()),
                source_file_sha256=catalog_sha,
                feature_summary=record.get("feature_summary") or [],
                provenance=source,
                selection_method="catalog_record",
                full_record=_record_full_scope(record),
                partial=bool(record.get("partial")),
            )
        expected_file_sha = record.get("expected_file_sha256")
        if expected_file_sha and expected_file_sha != candidate.get("source_file_sha256"):
            candidate["eligible"] = False
            candidate["exclusion_reason"] = "catalog_source_file_sha256_mismatch"
        expected_sequence_sha = record.get("expected_sequence_sha256")
        if expected_sequence_sha and expected_sequence_sha != candidate.get("sequence_sha256"):
            candidate["eligible"] = False
            candidate["exclusion_reason"] = "catalog_sequence_sha256_mismatch"
        results.append(candidate)
    return results


def _parse_embl(text: str, *, accession: str, endpoint: str) -> dict[str, Any]:
    record_count = sum(1 for line in text.splitlines() if line.strip() == "//")
    if record_count != 1:
        raise SourceError(
            f"ENA returned {record_count} EMBL records for exact accession {accession}",
            error_type="invalid_provider_record",
        )
    identifier = accession
    found_accession = accession
    description: list[str] = []
    topology = "unknown"
    feature_summary: list[dict[str, Any]] = []
    current_feature: dict[str, Any] | None = None
    in_sequence = False
    sequence_chunks: list[str] = []
    expected_length: int | None = None
    sequence_version: int | None = None
    for line in text.splitlines():
        if line.startswith("ID"):
            parts = [part.strip() for part in line[2:].split(";")]
            if parts and parts[0]:
                identifier = parts[0].split()[0]
            for part in parts[1:]:
                version_match = re.fullmatch(
                    r"SV\s+(\d+)", part, flags=re.IGNORECASE
                )
                if version_match:
                    sequence_version = int(version_match.group(1))
                    break
            if any(part.lower() == "circular" for part in parts):
                topology = "circular"
            elif any(part.lower() == "linear" for part in parts):
                topology = "linear"
            length_match = re.search(r"\b(\d+)\s+BP\.?\s*$", line, re.IGNORECASE)
            if length_match:
                expected_length = int(length_match.group(1))
        elif line.startswith("AC"):
            values = [item.strip() for item in line[2:].split(";") if item.strip()]
            if values:
                found_accession = values[0]
        elif line.startswith("DE"):
            description.append(line[2:].strip())
        elif line.startswith("FT"):
            body = line[2:]
            feature = re.match(r"^\s{3}(\S+)\s+(.+?)\s*$", body)
            if feature:
                current_feature = {
                    "type": feature.group(1),
                    "location": feature.group(2),
                    "label": feature.group(1),
                }
                feature_summary.append(current_feature)
            else:
                qualifier = re.match(r'^\s+/([^=]+)="?(.+?)"?\s*$', body)
                if qualifier and current_feature is not None:
                    key = qualifier.group(1)
                    value = qualifier.group(2).rstrip('"')
                    if key in {"label", "gene", "product", "note"} and current_feature.get("label") == current_feature.get("type"):
                        current_feature["label"] = value[:240]
        elif line.startswith("SQ"):
            in_sequence = True
        elif line.strip() == "//":
            in_sequence = False
        elif in_sequence:
            sequence_chunks.append(re.sub(r"[0-9\s]", "", line))
    sequence = "".join(sequence_chunks)
    normalized_sequence, _, _ = _normalize_sequence(sequence)
    if expected_length is not None and len(normalized_sequence) != expected_length:
        raise SourceError(
            "ENA EMBL declared length does not match the returned sequence",
            error_type="record_length_mismatch",
        )
    accession_base = found_accession.split(".", 1)[0]
    resolved_accession = (
        f"{accession_base}.{sequence_version}"
        if accession_base and sequence_version is not None
        else found_accession
    )
    if not _accession_matches(resolved_accession, accession):
        raise SourceError(
            "ENA returned a record whose accession does not match the exact request",
            error_type="provider_accession_mismatch",
        )
    display_name = " ".join(description).rstrip(".") or identifier
    return _candidate(
        record_id=resolved_accession or identifier,
        name=display_name,
        accession=resolved_accession or accession,
        aliases=[identifier, found_accession, accession],
        sequence=sequence,
        topology=topology,
        source_format="embl",
        source_path=endpoint,
        source_file_sha256=_sha256_bytes(text.encode("utf-8")),
        feature_summary=feature_summary,
        provenance={
            "provider": "ena",
            "database": "INSDC",
            "provider_record_id": resolved_accession or accession,
            "sequence_version": sequence_version,
            "retrieved_from": endpoint,
        },
        selection_method="exact_insdc_accession",
        full_record=True,
        partial=_description_declares_incomplete_scope(display_name),
    )


def _ena_url_is_allowed(url: str, *, expected_path: str | None = None) -> bool:
    """Accept only the fixed authoritative HTTPS host and ENA API paths."""

    try:
        parsed = urllib.parse.urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme != "https"
        or parsed.hostname != ENA_ALLOWED_HOST
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        return False
    if expected_path is not None:
        return parsed.path == expected_path or parsed.path.startswith(
            expected_path.rstrip("/") + "/"
        )
    return any(
        parsed.path == prefix or parsed.path.startswith(prefix)
        for prefix in ENA_ALLOWED_PATH_PREFIXES
    )


def _read_bounded_provider_response(
    response: Any,
    *,
    maximum_bytes: int,
    label: str,
) -> bytes:
    """Read one response without trusting a missing or malformed length header."""

    content_length = response.headers.get("Content-Length")
    if content_length not in (None, ""):
        try:
            declared_length = int(content_length)
        except (TypeError, ValueError) as exc:
            raise SourceError(
                f"{label} returned an invalid Content-Length header",
                error_type="invalid_provider_response",
            ) from exc
        if declared_length < 0 or declared_length > maximum_bytes:
            raise SourceError(
                f"{label} exceeds the size limit",
                error_type="provider_response_too_large",
            )
    raw = response.read(maximum_bytes + 1)
    if len(raw) > maximum_bytes:
        raise SourceError(
            f"{label} exceeds the size limit",
            error_type="provider_response_too_large",
        )
    return raw


def _curl_ena_get(
    url: str,
    *,
    timeout: int,
    maximum_bytes: int,
    expected_path: str,
    label: str,
) -> tuple[bytes, str]:
    """Run one bounded, non-redirecting curl GET on the fixed ENA host."""

    curl = shutil.which("curl")
    if not curl:
        raise FileNotFoundError("curl is not installed")
    if not _ena_url_is_allowed(url, expected_path=expected_path):
        raise urllib.error.URLError("request URL is outside the authoritative ENA API")

    descriptor, output_name = tempfile.mkstemp(prefix="aio-ena-", suffix=".response")
    os.close(descriptor)
    marker = "__AIO_ENA_HTTP__"
    try:
        try:
            completed = subprocess.run(
                [
                    curl,
                    "--silent",
                    "--show-error",
                    "--proto",
                    "=https",
                    "--max-redirs",
                    "0",
                    "--connect-timeout",
                    str(min(timeout, 5)),
                    "--max-time",
                    str(timeout),
                    "--max-filesize",
                    str(maximum_bytes),
                    "--user-agent",
                    USER_AGENT,
                    "--output",
                    output_name,
                    "--write-out",
                    f"{marker}%{{http_code}}\t%{{url_effective}}\t%{{size_download}}",
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=timeout + 2,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"{label} timed out") from exc

        status_text = ""
        effective_url = url
        downloaded_text = ""
        if marker in completed.stdout:
            status_text, effective_url, downloaded_text = completed.stdout.rsplit(
                marker, 1
            )[1].split("\t", 2)
        try:
            http_status = int(status_text)
        except ValueError:
            http_status = 0
        if completed.returncode == 28:
            raise TimeoutError(f"{label} timed out")
        if completed.returncode == 63:
            raise SourceError(
                f"{label} exceeds the size limit",
                error_type="provider_response_too_large",
            )
        if 300 <= http_status < 400:
            raise urllib.error.HTTPError(
                url,
                http_status,
                "provider redirect rejected",
                None,
                None,
            )
        if http_status >= 400:
            raise urllib.error.HTTPError(
                url,
                http_status,
                completed.stderr.strip()[:240] or f"HTTP {http_status}",
                None,
                None,
            )
        if completed.returncode != 0 or not 200 <= http_status < 300:
            raise urllib.error.URLError(
                completed.stderr.strip()
                or f"curl returned {completed.returncode} / HTTP {http_status}"
            )
        if not _ena_url_is_allowed(effective_url, expected_path=expected_path):
            raise urllib.error.URLError(
                "provider response left the authoritative ENA endpoint"
            )
        try:
            downloaded = int(float(downloaded_text))
        except ValueError:
            downloaded = maximum_bytes + 1
        path = Path(output_name)
        actual_size = path.stat().st_size
        if downloaded > maximum_bytes or actual_size > maximum_bytes:
            raise SourceError(
                f"{label} exceeds the size limit",
                error_type="provider_response_too_large",
            )
        return path.read_bytes(), effective_url
    finally:
        try:
            os.unlink(output_name)
        except FileNotFoundError:
            pass


class _RejectRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject provider redirects so curl and urllib enforce the same policy."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise urllib.error.HTTPError(
            newurl,
            code,
            "provider redirect rejected",
            headers,
            fp,
        )


def _snapgene_url_is_allowed(
    url: str,
    *,
    request_kind: str,
    entry: dict[str, Any] | None = None,
) -> bool:
    """Validate one fixed-host provider URL and, when supplied, its catalog identity."""

    try:
        parsed = urllib.parse.urlparse(url)
        port = parsed.port
    except (TypeError, ValueError):
        return False
    if (
        parsed.scheme != "https"
        or parsed.hostname != SNAPGENE_ALLOWED_HOST
        or port not in {None, 443}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return False
    decoded_path = urllib.parse.unquote(parsed.path)
    if (
        "\\" in decoded_path
        or "%" in decoded_path
        or ".." in decoded_path.split("/")
        or any(ord(character) < 32 or ord(character) == 127 for character in decoded_path)
    ):
        return False
    if request_kind == "detail":
        if not decoded_path.startswith(SNAPGENE_DETAIL_PATH_PREFIX) or parsed.query:
            return False
    elif request_kind == "download":
        if decoded_path != SNAPGENE_DOWNLOAD_PATH:
            return False
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if set(query) != {"set", "plasmid"} or any(len(values) != 1 for values in query.values()):
            return False
        if any(
            "%" in value
            or value in {".", ".."}
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
            for values in query.values()
            for value in values
        ):
            return False
    else:
        return False
    if entry is None:
        return True

    set_id = str(entry.get("set_id") or "")
    plasmid_id = urllib.parse.unquote(str(entry.get("plasmid_id") or ""))
    if (
        not set_id
        or not plasmid_id
        or "/" in set_id
        or "/" in plasmid_id
        or "\\" in set_id
        or "\\" in plasmid_id
        or "%" in set_id
        or "%" in plasmid_id
        or set_id in {".", ".."}
        or plasmid_id in {".", ".."}
        or any(
            ord(character) < 32 or ord(character) == 127
            for character in set_id + plasmid_id
        )
    ):
        return False
    if request_kind == "detail":
        return decoded_path == f"/plasmids/{set_id}/{plasmid_id}"
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    return query == {"set": [set_id], "plasmid": [plasmid_id]}


def _fetch_snapgene_http(
    url: str,
    *,
    request_kind: str,
    timeout: int,
    maximum_bytes: int,
) -> dict[str, Any]:
    """Perform one bounded, non-redirecting GET on the official SnapGene host."""

    if not _snapgene_url_is_allowed(url, request_kind=request_kind):
        raise ProviderFetchError(
            "Official provider URL failed local allowlist validation",
            error_type="invalid_provider_endpoint",
            unavailable=False,
            attempts=0,
            endpoint=url,
            request_kind=f"snapgene_{request_kind}",
            provider="snapgene",
            database="official_plasmid_resource",
            status="invalid_record",
        )
    timeout = max(1, min(int(timeout), MAX_SNAPGENE_TIMEOUT_SECONDS))
    maximum_bytes = max(1, min(int(maximum_bytes), MAX_SNAPGENE_FILE_BYTES))
    # urllib's incremental reader enforces the byte cap even when the provider
    # omits Content-Length. A post-download curl check would be too late.
    opener = urllib.request.build_opener(_RejectRedirectHandler())
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(request, timeout=timeout) as response:
            effective_url = response.geturl()
            if not _snapgene_url_is_allowed(
                effective_url, request_kind=request_kind
            ):
                raise ProviderFetchError(
                    "Official provider response left the allowlisted endpoint",
                    error_type="invalid_provider_endpoint",
                    unavailable=False,
                    attempts=1,
                    endpoint=effective_url,
                    request_kind=f"snapgene_{request_kind}",
                    provider="snapgene",
                    database="official_plasmid_resource",
                    status="invalid_record",
                )
            body = _read_bounded_provider_response(
                response,
                maximum_bytes=maximum_bytes,
                label="Official SnapGene response",
            )
            headers = {
                str(key).lower(): str(value).strip()
                for key, value in response.headers.items()
            }
            return {
                "body": body,
                "url": effective_url,
                "headers": headers,
                "status": int(getattr(response, "status", 200)),
                "attempts": 1,
            }
    except urllib.error.HTTPError as exc:
        unavailable = exc.code == 429 or exc.code >= 500
        raise ProviderFetchError(
            f"Official SnapGene provider returned HTTP {exc.code}",
            error_type=(
                "rate_limited"
                if exc.code == 429
                else "provider_unavailable"
                if exc.code >= 500
                else "provider_redirect_rejected"
                if 300 <= exc.code < 400
                else "provider_record_not_found"
                if exc.code == 404
                else "provider_request_rejected"
            ),
            unavailable=unavailable,
            attempts=1,
            endpoint=url,
            request_kind=f"snapgene_{request_kind}",
            provider="snapgene",
            database="official_plasmid_resource",
            status=None if unavailable else "invalid_record",
        ) from exc
    except SourceError as exc:
        raise ProviderFetchError(
            "Official SnapGene provider returned invalid bounded content",
            error_type=exc.error_type,
            unavailable=False,
            attempts=1,
            endpoint=url,
            request_kind=f"snapgene_{request_kind}",
            provider="snapgene",
            database="official_plasmid_resource",
            status="invalid_record",
        ) from exc
    except (TimeoutError, urllib.error.URLError) as exc:
        raise ProviderFetchError(
            "Official SnapGene provider is unavailable for this run",
            error_type=getattr(exc, "error_type", "provider_unavailable"),
            unavailable=True,
            attempts=1,
            endpoint=url,
            request_kind=f"snapgene_{request_kind}",
            provider="snapgene",
            database="official_plasmid_resource",
        ) from exc


def _snapgene_catalog_error(
    message: str,
    *,
    error_type: str,
    endpoint: str,
    request_kind: str,
) -> ProviderFetchError:
    return ProviderFetchError(
        message,
        error_type=error_type,
        unavailable=False,
        attempts=1,
        endpoint=endpoint,
        request_kind=request_kind,
        provider="snapgene",
        database="official_plasmid_resource",
        status="invalid_record",
    )


def _snapgene_page_metadata(raw: bytes, *, endpoint: str) -> dict[str, Any]:
    try:
        page = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _snapgene_catalog_error(
            "SnapGene detail page is not UTF-8",
            error_type="invalid_provider_response",
            endpoint=endpoint,
            request_kind="snapgene_detail",
        ) from exc
    match = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        page,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if not match:
        raise _snapgene_catalog_error(
            "SnapGene detail page is missing __NEXT_DATA__ metadata",
            error_type="invalid_provider_response",
            endpoint=endpoint,
            request_kind="snapgene_detail",
        )
    try:
        payload = json.loads(html.unescape(match.group(1)))
        metadata = payload["props"]["pageProps"]["plasmid"]
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise _snapgene_catalog_error(
            "SnapGene detail page metadata is malformed",
            error_type="invalid_provider_response",
            endpoint=endpoint,
            request_kind="snapgene_detail",
        ) from exc
    if not isinstance(metadata, dict):
        raise _snapgene_catalog_error(
            "SnapGene detail page plasmid metadata is malformed",
            error_type="invalid_provider_response",
            endpoint=endpoint,
            request_kind="snapgene_detail",
        )
    return metadata


def _provider_catalog_matches(
    path: Path,
    *,
    requested_name: str,
    catalog_record_id: str = "",
    expected_provider_catalog_sha256: str = "",
    expected_file_sha256: str = "",
    expected_sequence_sha256: str = "",
    expected_canonical_circular_sha256: str = "",
    expected_junction_profile_id: str = "",
) -> list[dict[str, Any]]:
    payload = _read_json(path)
    if payload.get("schema_version") != RECOMMENDATION_CATALOG_SCHEMA:
        raise SourceError(
            f"Official provider catalog schema_version must be {RECOMMENDATION_CATALOG_SCHEMA}",
            error_type="invalid_provider_catalog",
        )
    records = payload.get("records")
    if not isinstance(records, list):
        raise SourceError(
            "Official provider catalog records must be an array",
            error_type="invalid_provider_catalog",
        )
    catalog_sha256 = _sha256_file(path)
    if expected_provider_catalog_sha256 and (
        catalog_sha256 != expected_provider_catalog_sha256
    ):
        raise SourceError(
            "Provider catalog SHA-256 differs from the recommendation handoff",
            error_type="provider_catalog_hash_mismatch",
        )
    requested = _normal_text(requested_name)
    requested_record_id = str(catalog_record_id or "").strip()
    matches: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        aliases = record.get("aliases")
        if not isinstance(aliases, list) or any(
            not isinstance(item, str) or not item.strip() for item in aliases
        ):
            raise SourceError(
                "Official provider catalog record aliases must be a string array",
                error_type="invalid_provider_catalog_record",
            )
        names = [record.get("name"), *aliases]
        exact_name_match = bool(requested) and requested in {
            _normal_text(name) for name in names if name
        }
        exact_id_match = bool(requested_record_id) and (
            str(record.get("id") or "") == requested_record_id
        )
        if requested_record_id and not exact_id_match:
            continue
        if not requested_record_id and not exact_name_match:
            continue
        if requested and not exact_name_match:
            raise SourceError(
                "Provider catalog record ID and requested vector name do not identify the same record",
                error_type="provider_catalog_identity_mismatch",
            )
        provider = record.get("sequence_provider")
        if not isinstance(provider, dict) or provider.get("provider") != (
            "snapgene_official_plasmid_resource"
        ):
            raise SourceError(
                "Matched provider catalog record has an unsupported sequence provider",
                error_type="unsupported_provider_catalog_record",
            )
        required_text = (
            "id",
            "junction_profile_id",
            "name",
        )
        if any(not str(record.get(key) or "").strip() for key in required_text):
            raise SourceError(
                "Matched provider catalog record is missing identity metadata",
                error_type="invalid_provider_catalog_record",
            )
        provider_text = (
            "provider_record_id",
            "set_id",
            "plasmid_id",
            "expected_name",
            "expected_author",
            "expected_filename",
            "detail_page_url",
            "download_url",
            "expected_topology",
            "expected_file_sha256",
            "expected_sequence_sha256",
            "expected_canonical_circular_sha256",
        )
        if any(not str(provider.get(key) or "").strip() for key in provider_text):
            raise SourceError(
                "Matched provider catalog record is incomplete",
                error_type="invalid_provider_catalog_record",
            )
        for key in (
            "expected_download_bytes",
            "expected_sequence_length_bp",
        ):
            value = provider.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise SourceError(
                    f"Matched provider catalog record has invalid {key}",
                    error_type="invalid_provider_catalog_record",
                )
        for key in (
            "expected_file_sha256",
            "expected_sequence_sha256",
            "expected_canonical_circular_sha256",
        ):
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(provider[key])):
                raise SourceError(
                    f"Matched provider catalog record has invalid {key}",
                    error_type="invalid_provider_catalog_record",
                )
        detail_url = str(provider["detail_page_url"])
        download_url = str(provider["download_url"])
        if not _snapgene_url_is_allowed(
            detail_url, request_kind="detail", entry=provider
        ) or not _snapgene_url_is_allowed(
            download_url, request_kind="download", entry=provider
        ):
            raise SourceError(
                "Matched provider catalog record contains a URL outside the exact allowlist binding",
                error_type="invalid_provider_endpoint",
            )
        if str(provider["expected_name"]) != str(record["name"]):
            raise SourceError(
                "Provider expected_name differs from the catalog vector name",
                error_type="invalid_provider_catalog_record",
            )
        if expected_sequence_sha256 and str(
            provider["expected_sequence_sha256"]
        ) != str(expected_sequence_sha256):
            raise SourceError(
                "Provider catalog sequence hash differs from the recommendation handoff",
                error_type="provider_catalog_hash_mismatch",
            )
        if expected_file_sha256 and str(
            provider["expected_file_sha256"]
        ) != str(expected_file_sha256):
            raise SourceError(
                "Provider file hash differs from the recommendation handoff",
                error_type="provider_catalog_hash_mismatch",
            )
        if expected_canonical_circular_sha256 and str(
            provider["expected_canonical_circular_sha256"]
        ) != str(expected_canonical_circular_sha256):
            raise SourceError(
                "Provider catalog canonical circular hash differs from the recommendation handoff",
                error_type="provider_catalog_hash_mismatch",
            )
        if expected_junction_profile_id and str(
            record["junction_profile_id"]
        ) != str(expected_junction_profile_id):
            raise SourceError(
                "Junction profile ID differs from the recommendation handoff",
                error_type="provider_catalog_identity_mismatch",
            )
        matches.append(
            {
                "record": record,
                "provider": provider,
                "catalog_path": str(path.resolve()),
                "catalog_sha256": catalog_sha256,
                "catalog_id": payload.get("catalog_id"),
                "catalog_version": payload.get("catalog_version"),
            }
        )
    return matches


def _snapgene_catalog_candidate_untracked(
    binding: dict[str, Any],
    *,
    timeout: int,
    http_fetcher: Callable[..., dict[str, Any]] = _fetch_snapgene_http,
    snapgene_parser: Callable[..., dict[str, Any]] = _parse_snapgene_bytes,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    record = binding["record"]
    provider = binding["provider"]
    detail_url = str(provider["detail_page_url"])
    download_url = str(provider["download_url"])
    detail = http_fetcher(
        detail_url,
        request_kind="detail",
        timeout=min(timeout, MAX_SNAPGENE_TIMEOUT_SECONDS),
        maximum_bytes=MAX_SNAPGENE_DETAIL_BYTES,
    )
    if not _snapgene_url_is_allowed(
        str(detail.get("url") or ""), request_kind="detail", entry=provider
    ):
        raise _snapgene_catalog_error(
            "SnapGene detail response URL differs from the catalog binding",
            error_type="provider_identity_mismatch",
            endpoint=str(detail.get("url") or detail_url),
            request_kind="snapgene_detail",
        )
    detail_body = detail.get("body")
    detail_headers = detail.get("headers")
    if not isinstance(detail_body, bytes) or not isinstance(detail_headers, dict):
        raise _snapgene_catalog_error(
            "SnapGene detail response is malformed",
            error_type="invalid_provider_response",
            endpoint=detail_url,
            request_kind="snapgene_detail",
        )
    if not str(detail_headers.get("content-type") or "").lower().startswith(
        "text/html"
    ):
        raise _snapgene_catalog_error(
            "SnapGene detail response has an unexpected content type",
            error_type="invalid_provider_response",
            endpoint=detail_url,
            request_kind="snapgene_detail",
        )
    metadata = _snapgene_page_metadata(detail_body, endpoint=detail_url)
    expected_metadata = {
        "plasmidID": str(provider["plasmid_id"]),
        "setID": str(provider["set_id"]),
        "plasmidName": str(provider["expected_name"]),
        "plasmidAuthor": str(provider["expected_author"]),
        "plasmidFilename": str(provider["expected_filename"]),
        "plasmidTopology": str(provider["expected_topology"]),
        "plasmidSize": int(provider["expected_download_bytes"]),
    }
    mismatches = sorted(
        key for key, expected in expected_metadata.items() if metadata.get(key) != expected
    )
    if mismatches:
        raise _snapgene_catalog_error(
            "SnapGene detail metadata differs from the frozen catalog: "
            + ", ".join(mismatches),
            error_type="provider_metadata_mismatch",
            endpoint=detail_url,
            request_kind="snapgene_detail",
        )

    download = http_fetcher(
        download_url,
        request_kind="download",
        timeout=min(timeout, MAX_SNAPGENE_TIMEOUT_SECONDS),
        maximum_bytes=MAX_SNAPGENE_FILE_BYTES,
    )
    if not _snapgene_url_is_allowed(
        str(download.get("url") or ""), request_kind="download", entry=provider
    ):
        raise _snapgene_catalog_error(
            "SnapGene download response URL differs from the catalog binding",
            error_type="provider_identity_mismatch",
            endpoint=str(download.get("url") or download_url),
            request_kind="snapgene_download",
        )
    raw = download.get("body")
    headers = download.get("headers")
    if not isinstance(raw, bytes) or not isinstance(headers, dict):
        raise _snapgene_catalog_error(
            "SnapGene download response is malformed",
            error_type="invalid_provider_response",
            endpoint=download_url,
            request_kind="snapgene_download",
        )
    if not str(headers.get("content-type") or "").lower().startswith(
        "application/octet-stream"
    ):
        raise _snapgene_catalog_error(
            "SnapGene download has an unexpected content type",
            error_type="invalid_provider_response",
            endpoint=download_url,
            request_kind="snapgene_download",
        )
    disposition = str(headers.get("content-disposition") or "")
    filename_match = re.search(
        r'filename\s*=\s*"?([^";]+)"?', disposition, flags=re.IGNORECASE
    )
    if not filename_match or filename_match.group(1) != provider["expected_filename"]:
        raise _snapgene_catalog_error(
            "SnapGene download filename differs from the frozen catalog",
            error_type="provider_filename_mismatch",
            endpoint=download_url,
            request_kind="snapgene_download",
        )
    content_length = headers.get("content-length")
    parsed_content_length: int | None = None
    if content_length not in (None, ""):
        try:
            parsed_content_length = int(content_length)
        except (TypeError, ValueError):
            parsed_content_length = -1
    if len(raw) != int(provider["expected_download_bytes"]) or (
        parsed_content_length is not None
        and parsed_content_length != int(provider["expected_download_bytes"])
    ):
        raise _snapgene_catalog_error(
            "SnapGene download byte length differs from the frozen catalog",
            error_type="provider_length_mismatch",
            endpoint=download_url,
            request_kind="snapgene_download",
        )
    raw_sha256 = _sha256_bytes(raw)
    if raw_sha256 != provider["expected_file_sha256"]:
        raise _snapgene_catalog_error(
            "SnapGene downloaded-file SHA-256 differs from the frozen catalog",
            error_type="provider_file_sha256_mismatch",
            endpoint=download_url,
            request_kind="snapgene_download",
        )
    try:
        candidate = snapgene_parser(
            raw,
            selection_method="official_provider_catalog",
            topology_override="unknown",
        )
    except SourceError as exc:
        raise _snapgene_catalog_error(
            f"SnapGene provider record could not be parsed: {exc}",
            error_type=exc.error_type,
            endpoint=download_url,
            request_kind="snapgene_download",
        ) from exc
    validations = {
        "length_bp": int(provider["expected_sequence_length_bp"]),
        "topology": str(provider["expected_topology"]),
        "sequence_sha256": str(provider["expected_sequence_sha256"]),
        "canonical_circular_sha256": str(
            provider["expected_canonical_circular_sha256"]
        ),
    }
    drift = sorted(
        key for key, expected in validations.items() if candidate.get(key) != expected
    )
    if candidate.get("eligible") is not True:
        drift.append("eligible")
    if drift:
        raise _snapgene_catalog_error(
            "Parsed SnapGene sequence differs from the frozen catalog: "
            + ", ".join(sorted(set(drift))),
            error_type="provider_sequence_mismatch",
            endpoint=download_url,
            request_kind="snapgene_download",
        )

    candidate.update(
        {
            "id": str(record["id"]),
            "name": str(record["name"]),
            "aliases": [str(item) for item in record.get("aliases") or []],
            "selection_method": "official_provider_catalog",
            "source_path": download_url,
            "source_file_sha256": raw_sha256,
            "provenance": {
                "provider": "snapgene",
                "database": "official_plasmid_resource",
                "provider_record_id": provider["provider_record_id"],
                "provider_detail_url": detail_url,
                "provider_download_url": download_url,
                "provider_detail_sha256": _sha256_bytes(detail_body),
                "provider_file_sha256": raw_sha256,
                "provider_expected_name": provider["expected_name"],
                "provider_author": provider["expected_author"],
                "provider_filename": provider["expected_filename"],
                "catalog_path": binding["catalog_path"],
                "catalog_sha256": binding["catalog_sha256"],
                "catalog_id": binding.get("catalog_id"),
                "catalog_version": binding.get("catalog_version"),
                "catalog_record_id": record["id"],
                "junction_profile_id": record["junction_profile_id"],
                "attribution": provider.get("attribution") or {},
                "parser": "biopython_snapgene",
            },
        }
    )
    attempts = [
        {
            "provider": "snapgene",
            "database": "official_plasmid_resource",
            "request_kind": "snapgene_detail",
            "endpoint": detail_url,
            "status": "success",
            "attempts": int(detail.get("attempts") or 1),
            "record_count": 1,
            "response_sha256": _sha256_bytes(detail_body),
        },
        {
            "provider": "snapgene",
            "database": "official_plasmid_resource",
            "request_kind": "snapgene_download",
            "endpoint": download_url,
            "status": "success",
            "attempts": int(download.get("attempts") or 1),
            "record_count": 1,
            "response_sha256": raw_sha256,
        },
    ]
    return candidate, attempts


def _snapgene_catalog_candidate(
    binding: dict[str, Any],
    *,
    timeout: int,
    http_fetcher: Callable[..., dict[str, Any]] = _fetch_snapgene_http,
    snapgene_parser: Callable[..., dict[str, Any]] = _parse_snapgene_bytes,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Preserve successful provider transports when later validation fails."""

    received: list[dict[str, Any]] = []

    def tracked_fetcher(
        url: str,
        *,
        request_kind: str,
        timeout: int,
        maximum_bytes: int,
    ) -> dict[str, Any]:
        response = http_fetcher(
            url,
            request_kind=request_kind,
            timeout=timeout,
            maximum_bytes=maximum_bytes,
        )
        body = response.get("body")
        received.append(
            {
                "provider": "snapgene",
                "database": "official_plasmid_resource",
                "request_kind": f"snapgene_{request_kind}",
                "endpoint": str(response.get("url") or url),
                "status": "response_received",
                "attempts": int(response.get("attempts") or 1),
                "record_count": 1,
                "response_sha256": (
                    _sha256_bytes(body) if isinstance(body, bytes) else None
                ),
            }
        )
        return response

    try:
        return _snapgene_catalog_candidate_untracked(
            binding,
            timeout=timeout,
            http_fetcher=tracked_fetcher,
            snapgene_parser=snapgene_parser,
        )
    except ProviderFetchError as exc:
        exc.prior_attempts = received
        raise


def _apply_official_provider_identity_binding(
    candidate: dict[str, Any],
    binding: dict[str, Any],
) -> None:
    """Prevent a fallback source from replacing a frozen vector molecule."""

    provider = binding["provider"]
    sequence_matches = candidate.get("sequence_sha256") == provider.get(
        "expected_sequence_sha256"
    )
    circular_matches = candidate.get(
        "canonical_circular_sha256"
    ) == provider.get("expected_canonical_circular_sha256")
    identity_matches = (
        int(candidate.get("length_bp") or 0)
        == int(provider["expected_sequence_length_bp"])
        and candidate.get("topology") == provider.get("expected_topology")
        and (sequence_matches or circular_matches)
    )
    binding_match_mode = (
        "raw_sequence_sha256"
        if sequence_matches
        else "canonical_circular_sha256"
        if circular_matches
        else "none"
    )
    provenance = candidate.setdefault("provenance", {})
    provenance.update(
        {
            "provider_binding_catalog_record_id": binding["record"]["id"],
            "provider_binding_catalog_path": binding["catalog_path"],
            "provider_binding_catalog_sha256": binding["catalog_sha256"],
            "provider_binding_expected_file_sha256": provider[
                "expected_file_sha256"
            ],
            "provider_binding_expected_sequence_sha256": provider[
                "expected_sequence_sha256"
            ],
            "provider_binding_expected_canonical_circular_sha256": provider[
                "expected_canonical_circular_sha256"
            ],
            "junction_profile_id": binding["record"]["junction_profile_id"],
            "provider_binding_verified": bool(identity_matches),
            "provider_binding_match_mode": binding_match_mode,
        }
    )
    if identity_matches:
        # Normalize the successful identity binding for downstream consumers
        # while retaining the original source/file provenance above. Circular
        # records can be rotated or reverse-complemented without becoming a
        # different molecule, so the explicit match mode records which frozen
        # digest established equivalence.
        provenance.update(
            {
                "catalog_record_id": binding["record"]["id"],
                "catalog_path": binding["catalog_path"],
                "catalog_sha256": binding["catalog_sha256"],
            }
        )
    if not identity_matches:
        candidate["eligible"] = False
        candidate["exclusion_reason"] = "official_provider_binding_sequence_mismatch"
        candidate["required_confirmations"] = ["exact_provider_bound_source_required"]


def _fetch_ena_embl(
    accession: str,
    *,
    timeout: int = 12,
    retries: int = 2,
) -> tuple[str, str, int]:
    if len(accession) > 64 or not ACCESSION_RE.fullmatch(accession):
        raise ProviderFetchError(
            "Exact INSDC accession syntax is invalid",
            error_type="invalid_accession",
            unavailable=False,
            attempts=0,
            endpoint=ENA_EMBL_BASE,
        )
    endpoint = f"{ENA_EMBL_BASE}/{urllib.parse.quote(accession, safe='._-')}?download=true"
    if not _ena_url_is_allowed(endpoint, expected_path="/ena/browser/api/embl"):
        raise ProviderFetchError(
            "Exact accession endpoint failed local URL validation",
            error_type="invalid_provider_endpoint",
            unavailable=False,
            attempts=0,
            endpoint=ENA_EMBL_BASE,
        )
    opener = urllib.request.build_opener(_RejectRedirectHandler())
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        request = urllib.request.Request(endpoint, headers={"User-Agent": USER_AGENT})
        try:
            if shutil.which("curl"):
                raw, final_url = _curl_ena_get(
                    endpoint,
                    timeout=timeout,
                    maximum_bytes=MAX_PROVIDER_RESPONSE_BYTES,
                    expected_path="/ena/browser/api/embl",
                    label="ENA exact-accession response",
                )
            else:
                with opener.open(request, timeout=timeout) as response:
                    final_url = response.geturl()
                    if not _ena_url_is_allowed(
                        final_url, expected_path="/ena/browser/api/embl"
                    ):
                        raise urllib.error.URLError(
                            "provider response left the authoritative ENA EMBL endpoint"
                        )
                    raw = _read_bounded_provider_response(
                        response,
                        maximum_bytes=MAX_PROVIDER_RESPONSE_BYTES,
                        label="ENA exact-accession response",
                    )
            return raw.decode("utf-8"), final_url, attempt
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise ProviderFetchError(
                    f"INSDC accession was not found: {accession}",
                    error_type="accession_not_found",
                    unavailable=False,
                    attempts=attempt,
                    endpoint=endpoint,
                ) from exc
            if 400 <= exc.code < 500 and exc.code != 429:
                raise ProviderFetchError(
                    f"Exact accession request was rejected: HTTP {exc.code}",
                    error_type="provider_request_rejected",
                    unavailable=False,
                    attempts=attempt,
                    endpoint=endpoint,
                ) from exc
            last_error = exc
        except (TimeoutError, urllib.error.URLError) as exc:
            last_error = exc
        if attempt < retries:
            time.sleep(0.25 * attempt)
    error_type = "network_timeout" if isinstance(last_error, TimeoutError) or isinstance(getattr(last_error, "reason", None), TimeoutError) else "provider_unavailable"
    raise ProviderFetchError(
        "ENA exact-accession endpoint is unavailable for this run",
        error_type=error_type,
        unavailable=True,
        attempts=retries,
        endpoint=endpoint,
    )


def _ena_description_query(requested_name: str) -> str:
    """Build one quoted EBI Search query without query-language injection."""

    name = str(requested_name or "").strip()
    if (
        not name
        or len(name) > MAX_NAME_QUERY_CHARS
        or any(ord(character) < 32 or ord(character) == 127 for character in name)
    ):
        raise ProviderFetchError(
            "Vector name is empty, too long, or contains control characters",
            error_type="invalid_name_query",
            unavailable=False,
            attempts=0,
            endpoint=ENA_EBI_SEARCH,
            request_kind="name_search",
        )
    escaped = (
        name.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("*", "\\*")
        .replace("?", "\\?")
    )
    return f'description:"{escaped}"'


def _fetch_ena_name_metadata(
    requested_name: str,
    *,
    timeout: int = 10,
    retries: int = 1,
    limit: int = MAX_NAME_SEARCH_METADATA_RESULTS,
) -> tuple[list[dict[str, Any]], str, int, bool, int | None, str]:
    """Discover bounded INSDC accessions from the official EBI EMBL index.

    Metadata never supplies vector bases. Callers must fetch every returned
    accession through ``_fetch_ena_embl`` before it can become eligible.
    """

    query = _ena_description_query(requested_name)
    timeout = max(1, min(int(timeout), MAX_NAME_SEARCH_TIMEOUT_SECONDS))
    retries = max(1, min(int(retries), 1))
    result_limit = max(1, min(int(limit), MAX_NAME_SEARCH_METADATA_RESULTS))
    # One extra row is requested as a defensive truncation probe; EBI Search's
    # hitCount remains authoritative for deciding whether identity is unique.
    search_size = result_limit + 1
    params = urllib.parse.urlencode(
        {
            "query": query,
            "format": "json",
            "size": str(search_size),
            "fields": "description,molecule_type",
        }
    )
    endpoint = f"{ENA_EBI_SEARCH}?{params}"
    if not _ena_url_is_allowed(
        endpoint, expected_path="/ebisearch/ws/rest/embl"
    ):
        raise ProviderFetchError(
            "ENA name-search endpoint failed local URL validation",
            error_type="invalid_provider_endpoint",
            unavailable=False,
            attempts=0,
            endpoint=ENA_EBI_SEARCH,
            request_kind="name_search",
        )

    opener = urllib.request.build_opener(_RejectRedirectHandler())
    request = urllib.request.Request(endpoint, headers={"User-Agent": USER_AGENT})
    try:
        if shutil.which("curl"):
            raw, final_url = _curl_ena_get(
                endpoint,
                timeout=timeout,
                maximum_bytes=MAX_NAME_SEARCH_RESPONSE_BYTES,
                expected_path="/ebisearch/ws/rest/embl",
                label="ENA name-search response",
            )
        else:
            with opener.open(request, timeout=timeout) as response:
                final_url = response.geturl()
                if not _ena_url_is_allowed(
                    final_url, expected_path="/ebisearch/ws/rest/embl"
                ):
                    raise urllib.error.URLError(
                        "provider response left the authoritative EBI EMBL index"
                    )
                raw = _read_bounded_provider_response(
                    response,
                    maximum_bytes=MAX_NAME_SEARCH_RESPONSE_BYTES,
                    label="ENA name-search response",
                )
    except urllib.error.HTTPError as exc:
        unavailable = exc.code == 429 or exc.code >= 500
        raise ProviderFetchError(
            f"ENA name search failed with HTTP {exc.code}",
            error_type=(
                "rate_limited"
                if exc.code == 429
                else "provider_unavailable"
                if exc.code >= 500
                else "provider_request_rejected"
            ),
            unavailable=unavailable,
            attempts=1,
            endpoint=endpoint,
            request_kind="name_search",
        ) from exc
    except (TimeoutError, urllib.error.URLError) as exc:
        reason = getattr(exc, "reason", None)
        error_type = (
            "network_timeout"
            if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError)
            else "provider_unavailable"
        )
        raise ProviderFetchError(
            "ENA name-search endpoint is unavailable for this run",
            error_type=error_type,
            unavailable=True,
            attempts=1,
            endpoint=endpoint,
            request_kind="name_search",
        ) from exc
    except SourceError as exc:
        raise ProviderFetchError(
            str(exc),
            error_type=exc.error_type,
            unavailable=True,
            attempts=1,
            endpoint=endpoint,
            request_kind="name_search",
        ) from exc

    try:
        payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderFetchError(
            "ENA name search returned invalid JSON",
            error_type="invalid_provider_response",
            unavailable=True,
            attempts=1,
            endpoint=endpoint,
            request_kind="name_search",
        ) from exc
    if not isinstance(payload, dict):
        raise ProviderFetchError(
            "ENA name search returned an unexpected payload",
            error_type="invalid_provider_response",
            unavailable=True,
            attempts=1,
            endpoint=endpoint,
            request_kind="name_search",
        )

    rows = [
        row for row in (payload.get("entries") or []) if isinstance(row, dict)
    ]
    raw_hit_count = payload.get("hitCount")
    authoritative_hit_count: int | None = None
    if not isinstance(raw_hit_count, bool):
        try:
            parsed_hit_count = int(raw_hit_count)
        except (TypeError, ValueError):
            parsed_hit_count = -1
        if parsed_hit_count >= len(rows) and parsed_hit_count >= 0:
            authoritative_hit_count = parsed_hit_count
    truncated = (
        authoritative_hit_count is None
        or authoritative_hit_count > result_limit
        or len(rows) > result_limit
    )
    hits: list[dict[str, Any]] = []
    seen_accessions: set[str] = set()
    for row in rows[:result_limit]:
        accession = str(row.get("id") or row.get("accession") or "").strip()
        if (
            not accession
            or len(accession) > 64
            or not ACCESSION_RE.fullmatch(accession)
        ):
            continue
        normalized_accession = _normal_accession(accession)
        if normalized_accession in seen_accessions:
            continue
        seen_accessions.add(normalized_accession)
        fields = row.get("fields") if isinstance(row.get("fields"), dict) else {}

        def first_field(name: str) -> str:
            value = fields.get(name)
            if isinstance(value, list) and value:
                return str(value[0] or "").strip()
            return str(value or "").strip()

        hits.append(
            {
                "accession": accession,
                "description": first_field("description"),
                "base_count": None,
                "mol_type": first_field("molecule_type"),
            }
        )
    hits.sort(key=lambda item: _name_hit_rank(item, requested_name=requested_name))
    return (
        hits[:MAX_NAME_SEARCH_RECORD_FETCHES],
        final_url,
        1,
        truncated,
        authoritative_hit_count,
        _sha256_bytes(raw),
    )


def _candidate_names(candidate: dict[str, Any]) -> list[str]:
    return [
        str(candidate.get("id") or ""),
        str(candidate.get("name") or ""),
        str(candidate.get("accession") or ""),
        *[str(item) for item in candidate.get("aliases") or []],
    ]


def _assess_match(candidate: dict[str, Any], *, requested_name: str, accession: str) -> None:
    if accession and _accession_matches(str(candidate.get("accession") or ""), accession):
        candidate["match"] = {"kind": "exact_accession", "matched_alias": candidate.get("accession")}
        return
    if candidate.get("selection_method") == "explicit_vector_file":
        candidate["match"] = {"kind": "explicit_file", "matched_alias": None}
        return
    if requested_name:
        requested = _normal_text(requested_name)
        for item in _candidate_names(candidate):
            if item and _normal_text(item) == requested:
                candidate["match"] = {"kind": "exact_name_or_alias", "matched_alias": item}
                return
    if candidate.get("selection_method") in {"workspace_resolved_vector", "workspace_sequence_artifact"} and not requested_name and not accession:
        candidate["match"] = {"kind": "explicit_workspace_artifact", "matched_alias": None}
        return
    candidate["match"] = {"kind": "candidate_only", "matched_alias": None}


def _merge_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sequence_groups: dict[str, list[dict[str, Any]]] = {}
    metadata: list[dict[str, Any]] = []
    for candidate in candidates:
        equivalence_sha = (
            candidate.get("canonical_circular_sha256")
            or candidate.get("sequence_sha256")
        )
        if equivalence_sha:
            sequence_groups.setdefault(str(equivalence_sha), []).append(candidate)
        else:
            metadata.append(candidate)

    merged: list[dict[str, Any]] = []
    match_rank = {
        "explicit_file": 0,
        "exact_accession": 1,
        "exact_name_or_alias": 2,
        "authoritative_exact_name": 3,
        "explicit_workspace_artifact": 4,
        "name_search_candidate": 5,
        "candidate_only": 6,
        "unassessed": 7,
    }
    for equivalence_sha, group in sequence_groups.items():
        group.sort(
            key=lambda item: (
                0 if item.get("eligible") else 1,
                SOURCE_PRIORITY.get(str(item.get("selection_method")), 99),
            )
        )
        primary = dict(group[0])
        primary["aliases"] = list(dict.fromkeys(item for member in group for item in (member.get("aliases") or [])))
        primary["evidence"] = [member.get("provenance") or {} for member in group]
        primary["equivalent_sequence_sha256"] = list(
            dict.fromkeys(
                str(member.get("sequence_sha256") or "")
                for member in group
                if member.get("sequence_sha256")
            )
        )
        best_match = min((member.get("match") or {} for member in group), key=lambda item: match_rank.get(str(item.get("kind")), 99))
        primary["match"] = best_match
        known_topologies = sorted({str(member.get("topology")) for member in group if member.get("topology") in {"circular", "linear"}})
        if len(known_topologies) == 1:
            primary["topology"] = known_topologies[0]
        elif len(known_topologies) > 1:
            primary["topology"] = "unknown"
            primary["required_confirmations"] = ["conflicting_topology_evidence"]
        primary["eligible"] = any(bool(member.get("eligible")) for member in group)
        if primary["eligible"]:
            primary["exclusion_reason"] = None
        primary["candidate_id"] = (
            "vector-sha256-"
            + equivalence_sha.removeprefix("sha256:")[:16]
        )
        merged.append(primary)

    for candidate in metadata:
        stable = "|".join(
            [
                str(candidate.get("accession") or ""),
                str(candidate.get("id") or ""),
                str(candidate.get("source_path") or ""),
                str(candidate.get("exclusion_reason") or ""),
            ]
        )
        candidate["candidate_id"] = "vector-metadata-" + hashlib.sha256(stable.encode("utf-8")).hexdigest()[:16]
        merged.append(candidate)
    merged.sort(
        key=lambda item: (
            0 if item.get("eligible") else 1,
            match_rank.get(str((item.get("match") or {}).get("kind")), 99),
            SOURCE_PRIORITY.get(str(item.get("selection_method")), 99),
            int(item.get("discovery_rank", 1_000_000)),
            str(item.get("candidate_id")),
        )
    )
    return merged


def _candidate_summary(candidate: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidate_id": candidate.get("candidate_id"),
        "id": candidate.get("id"),
        "name": candidate.get("name"),
        "accession": candidate.get("accession"),
        "length_bp": candidate.get("length_bp"),
        "topology": candidate.get("topology"),
        "source_format": candidate.get("source_format"),
        "sequence_sha256": candidate.get("sequence_sha256"),
        "canonical_circular_sha256": candidate.get(
            "canonical_circular_sha256"
        ),
        "eligible": bool(candidate.get("eligible")),
        "exclusion_reason": candidate.get("exclusion_reason"),
        "full_record": bool(candidate.get("full_record")),
        "partial": bool(candidate.get("partial")),
        "discovery_rank": candidate.get("discovery_rank"),
        "match": candidate.get("match"),
        "required_confirmations": candidate.get("required_confirmations") or [],
        "provenance": candidate.get("provenance") or {},
    }


def _selected_record(candidate: dict[str, Any], *, method: str) -> dict[str, Any]:
    return {
        "candidate_id": candidate["candidate_id"],
        "id": candidate["id"],
        "name": candidate["name"],
        "accession": candidate.get("accession"),
        "sequence": candidate["sequence"],
        "length_bp": candidate["length_bp"],
        "topology": candidate["topology"],
        "source_format": candidate["source_format"],
        "source_path": candidate["source_path"],
        "source_file_sha256": candidate["source_file_sha256"],
        "sequence_sha256": candidate["sequence_sha256"],
        "canonical_circular_sha256": candidate.get(
            "canonical_circular_sha256"
        ),
        "feature_summary": candidate.get("feature_summary") or [],
        "full_record": bool(candidate.get("full_record")),
        "partial": bool(candidate.get("partial")),
        "selection": {
            "method": method,
            "explicit": method in {"selected_candidate_id", "explicit_vector_file", "exact_insdc_accession"},
            "matched_alias": (candidate.get("match") or {}).get("matched_alias"),
        },
        "provenance": {
            **(candidate.get("provenance") or {}),
            "evidence": candidate.get("evidence") or [candidate.get("provenance") or {}],
        },
    }


def resolve_vector(
    *,
    requested_vector: str = "",
    accession: str = "",
    vector_files: Iterable[Path] = (),
    workspace_artifacts: Iterable[Path] = (),
    provider_responses: Iterable[Path] = (),
    catalogs: Iterable[Path] = (),
    provider_catalogs: Iterable[Path] = (),
    provider_catalog_record_id: str = "",
    expected_provider_catalog_sha256: str = "",
    expected_file_sha256: str = "",
    expected_sequence_sha256: str = "",
    expected_canonical_circular_sha256: str = "",
    expected_junction_profile_id: str = "",
    selected_candidate_id: str = "",
    topology: str = "unknown",
    no_network: bool = False,
    disable_name_search: bool = False,
    timeout: int = 12,
    fetcher: Callable[..., tuple[str, str, int]] = _fetch_ena_embl,
    name_searcher: Callable[
        ..., tuple[list[dict[str, Any]], str, int, bool, int | None, str]
    ] = _fetch_ena_name_metadata,
    snapgene_http_fetcher: Callable[..., dict[str, Any]] = _fetch_snapgene_http,
    snapgene_parser: Callable[..., dict[str, Any]] = _parse_snapgene_bytes,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    requested_vector = str(requested_vector or "").strip()
    accession = str(accession or "").strip()
    vector_files = tuple(Path(value) for value in vector_files)
    provider_catalog_record_id = str(provider_catalog_record_id or "").strip()
    expected_provider_catalog_sha256 = str(
        expected_provider_catalog_sha256 or ""
    ).strip()
    expected_file_sha256 = str(expected_file_sha256 or "").strip()
    expected_sequence_sha256 = str(expected_sequence_sha256 or "").strip()
    expected_canonical_circular_sha256 = str(
        expected_canonical_circular_sha256 or ""
    ).strip()
    expected_junction_profile_id = str(expected_junction_profile_id or "").strip()
    provider_identity_pins_supplied = any(
        (
            provider_catalog_record_id,
            expected_provider_catalog_sha256,
            expected_sequence_sha256,
            expected_canonical_circular_sha256,
            expected_junction_profile_id,
        )
    )
    direct_upload_file_hash_pin = bool(
        len(vector_files) == 1
        and expected_file_sha256
        and not provider_identity_pins_supplied
    )
    timeout = max(1, min(int(timeout), 30))
    if accession and not ACCESSION_RE.fullmatch(accession):
        source_errors: list[dict[str, Any]] = [
            {
                "source_type": "exact_accession",
                "source": accession,
                "error_type": "invalid_accession",
                "message": "Exact INSDC accession syntax is invalid",
            }
        ]
    else:
        source_errors = []
    for label, value in (
        ("expected_provider_catalog_sha256", expected_provider_catalog_sha256),
        ("expected_file_sha256", expected_file_sha256),
        ("expected_sequence_sha256", expected_sequence_sha256),
        (
            "expected_canonical_circular_sha256",
            expected_canonical_circular_sha256,
        ),
    ):
        if value and not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
            source_errors.append(
                {
                    "source_type": (
                        "vector_file"
                        if label == "expected_file_sha256"
                        and direct_upload_file_hash_pin
                        else "official_provider_catalog"
                    ),
                    "source": (
                        str(vector_files[0].expanduser().resolve())
                        if label == "expected_file_sha256"
                        and direct_upload_file_hash_pin
                        else provider_catalog_record_id or requested_vector
                    ),
                    "error_type": (
                        "invalid_explicit_vector_file_hash"
                        if label == "expected_file_sha256"
                        and direct_upload_file_hash_pin
                        else "invalid_provider_handoff_hash"
                    ),
                    "message": f"{label} must be a lowercase sha256 digest",
                }
            )
    if expected_junction_profile_id and not re.fullmatch(
        r"[a-z0-9][a-z0-9_.-]{0,127}", expected_junction_profile_id
    ):
        source_errors.append(
            {
                "source_type": "official_provider_catalog",
                "source": provider_catalog_record_id or requested_vector,
                "error_type": "invalid_provider_handoff_profile",
                "message": (
                    "expected_junction_profile_id must be a stable lowercase ID"
                ),
            }
        )
    candidates: list[dict[str, Any]] = []
    provider_attempts: list[dict[str, Any]] = []
    configured_source_plan: list[dict[str, str]] = []
    completed_source_ids: set[str] = set()

    def collect(source_type: str, source: Path, loader: Callable[[], list[dict[str, Any]]]) -> None:
        try:
            candidates.extend(loader())
        except (SourceError, OSError) as exc:
            source_errors.append(
                {
                    "source_type": source_type,
                    "source": str(source.expanduser().resolve()),
                    "error_type": getattr(exc, "error_type", "invalid_source"),
                    "message": str(exc),
                }
            )

    for value in vector_files:
        path = Path(value)
        collect(
            "vector_file",
            path,
            lambda path=path: [
                _parse_sequence_file(
                    path.expanduser().resolve(),
                    selection_method="explicit_vector_file",
                    topology=topology,
                )
            ],
        )
    if direct_upload_file_hash_pin:
        for candidate in candidates:
            if candidate.get("selection_method") != "explicit_vector_file":
                continue
            if candidate.get("source_file_sha256") == expected_file_sha256:
                continue
            candidate["eligible"] = False
            candidate["exclusion_reason"] = "explicit_vector_file_sha256_mismatch"
            candidate["required_confirmations"] = []
            source_errors.append(
                {
                    "source_type": "vector_file",
                    "source": str(vector_files[0].expanduser().resolve()),
                    "error_type": "explicit_vector_file_sha256_mismatch",
                    "message": (
                        "Uploaded vector bytes differ from the server-verified "
                        "artifact hash"
                    ),
                }
            )
    for value in workspace_artifacts:
        path = Path(value)
        collect(
            "workspace_artifact",
            path,
            lambda path=path: _workspace_candidates(path, topology=topology),
        )
    for value in catalogs:
        path = Path(value)
        collect(
            "catalog",
            path,
            lambda path=path: _catalog_candidates(
                path.expanduser().resolve(),
                requested_name=requested_vector,
                accession=accession,
            ),
        )
    for value in provider_responses:
        path = Path(value)
        collect(
            "provider_response",
            path,
            lambda path=path: _provider_response_candidates(path.expanduser().resolve()),
        )

    for candidate in candidates:
        _assess_match(candidate, requested_name=requested_vector, accession=accession)

    provider_bindings: list[dict[str, Any]] = []
    for value in provider_catalogs:
        path = Path(value).expanduser().resolve()
        try:
            provider_bindings.extend(
                _provider_catalog_matches(
                    path,
                    requested_name=requested_vector,
                    catalog_record_id=provider_catalog_record_id,
                    expected_provider_catalog_sha256=(
                        expected_provider_catalog_sha256
                    ),
                    expected_file_sha256=(
                        "" if direct_upload_file_hash_pin else expected_file_sha256
                    ),
                    expected_sequence_sha256=expected_sequence_sha256,
                    expected_canonical_circular_sha256=(
                        expected_canonical_circular_sha256
                    ),
                    expected_junction_profile_id=expected_junction_profile_id,
                )
            )
        except (SourceError, OSError) as exc:
            source_errors.append(
                {
                    "source_type": "official_provider_catalog",
                    "source": str(path),
                    "error_type": getattr(exc, "error_type", "invalid_source"),
                    "message": str(exc),
                }
            )
    if provider_catalog_record_id and not provider_bindings:
        source_errors.append(
            {
                "source_type": "official_provider_catalog",
                "source": provider_catalog_record_id,
                "error_type": "provider_catalog_record_not_found",
                "message": (
                    "No configured provider catalog contains the exact selected "
                    "record with the supplied identity hashes."
                ),
            }
        )
    unique_bindings: dict[str, dict[str, Any]] = {}
    for binding in provider_bindings:
        identity = json.dumps(
            {
                "catalog_id": binding.get("catalog_id"),
                "catalog_version": binding.get("catalog_version"),
                "catalog_sha256": binding.get("catalog_sha256"),
                "record_id": binding["record"].get("id"),
                "junction_profile_id": binding["record"].get(
                    "junction_profile_id"
                ),
                "provider": binding["provider"],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        unique_bindings.setdefault(identity, binding)
    if len(unique_bindings) > 1:
        source_errors.append(
            {
                "source_type": "official_provider_catalog",
                "source": "multiple_configured_catalogs",
                "error_type": "ambiguous_provider_catalog_alias",
                "message": (
                    "The requested vector alias maps to multiple non-equivalent "
                    "official provider records."
                ),
            }
        )
    active_provider_binding = (
        next(iter(unique_bindings.values())) if len(unique_bindings) == 1 else None
    )
    handoff_pins_supplied = bool(
        provider_identity_pins_supplied
        or (expected_file_sha256 and not direct_upload_file_hash_pin)
    )
    complete_handoff_pins = all(
        (
            provider_catalog_record_id,
            expected_provider_catalog_sha256,
            expected_file_sha256,
            expected_sequence_sha256,
            expected_canonical_circular_sha256,
            expected_junction_profile_id,
        )
    )
    if handoff_pins_supplied and not complete_handoff_pins:
        source_errors.append(
            {
                "source_type": "official_provider_catalog",
                "source": provider_catalog_record_id or requested_vector,
                "error_type": "incomplete_provider_handoff",
                "message": (
                    "A provider handoff is atomic: catalog record ID, catalog "
                    "SHA-256, provider file SHA-256, raw sequence SHA-256, "
                    "canonical circular SHA-256, and junction profile ID are "
                    "all required."
                ),
            }
        )
    provider_handoff_valid = not handoff_pins_supplied or complete_handoff_pins
    if handoff_pins_supplied:
        if provider_handoff_valid and active_provider_binding is not None:
            for candidate in candidates:
                _apply_official_provider_identity_binding(
                    candidate,
                    active_provider_binding,
                )
        else:
            for candidate in candidates:
                candidate["eligible"] = False
                candidate["exclusion_reason"] = "provider_handoff_binding_unavailable"
                candidate["required_confirmations"] = [
                    "valid_provider_handoff_required"
                ]

    identity_basis = (
        "frozen_recommendation_handoff"
        if complete_handoff_pins and active_provider_binding is not None
        else "explicit_query"
        if requested_vector or accession
        else "none"
    )
    if requested_vector and not accession:
        if active_provider_binding is not None and provider_handoff_valid:
            configured_source_plan.append(
                {
                    "source_id": "official_provider_catalog",
                    "provider": str(
                        active_provider_binding["provider"].get("provider")
                        or "snapgene"
                    ),
                    "strategy": "exact_hash_bound_provider_record",
                }
            )
        if not provider_catalog_record_id or active_provider_binding is not None:
            configured_source_plan.append(
                {
                    "source_id": "ena_name_search",
                    "provider": "ena",
                    "strategy": "bounded_name_search_and_exact_record_fetch",
                }
            )
    if accession and ACCESSION_RE.fullmatch(accession):
        configured_source_plan.append(
            {
                "source_id": "ena_exact_accession",
                "provider": "ena",
                "strategy": "exact_accession_fetch",
            }
        )
    suppressed_source_ids = set()
    if no_network:
        suppressed_source_ids.update(
            item["source_id"] for item in configured_source_plan
        )
    if disable_name_search:
        suppressed_source_ids.add("ena_name_search")

    local_merged = _merge_candidates(candidates)
    selected_local_available = bool(selected_candidate_id) and any(
        candidate.get("eligible")
        and candidate.get("candidate_id") == selected_candidate_id
        for candidate in local_merged
    )
    has_eligible_local_evidence = any(
        candidate.get("eligible") for candidate in local_merged
    )
    should_try_official_provider = (
        bool(requested_vector or provider_catalog_record_id)
        and not accession
        and not no_network
        and not selected_local_available
        and not has_eligible_local_evidence
        and len(unique_bindings) == 1
        and provider_handoff_valid
    )
    official_provider_failed = False
    if should_try_official_provider:
        binding = active_provider_binding
        assert binding is not None
        try:
            fetched, attempts = _snapgene_catalog_candidate(
                binding,
                timeout=timeout,
                http_fetcher=snapgene_http_fetcher,
                snapgene_parser=snapgene_parser,
            )
            _assess_match(
                fetched,
                requested_name=requested_vector,
                accession=accession,
            )
            if provider_catalog_record_id:
                fetched["match"] = {
                    "kind": "exact_name_or_alias",
                    "matched_alias": provider_catalog_record_id,
                }
            if handoff_pins_supplied:
                _apply_official_provider_identity_binding(fetched, binding)
            candidates.append(fetched)
            provider_attempts.extend(attempts)
        except ProviderFetchError as exc:
            provider_attempts.extend(exc.prior_attempts)
            provider_attempts.append(exc.payload())
            official_provider_failed = True
        finally:
            completed_source_ids.add("official_provider_catalog")

    has_eligible_evidence = any(candidate.get("eligible") for candidate in candidates)
    should_search_name = (
        bool(requested_vector)
        and not accession
        and not no_network
        and not disable_name_search
        and not selected_local_available
        and not has_eligible_evidence
        and len(unique_bindings) <= 1
        and (not provider_catalog_record_id or len(unique_bindings) == 1)
        and provider_handoff_valid
    )
    if should_search_name:
        try:
            (
                hits,
                search_endpoint,
                search_attempt_count,
                search_truncated,
                authoritative_hit_count,
                search_response_sha256,
            ) = name_searcher(
                requested_vector,
                timeout=min(timeout, MAX_NAME_SEARCH_TIMEOUT_SECONDS),
                retries=1,
                limit=MAX_NAME_SEARCH_METADATA_RESULTS,
            )
            unique_exact_metadata_claim = (
                not search_truncated
                and authoritative_hit_count == 1
                and len(hits) == 1
                and _descriptions_match_exactly(
                    hits[0].get("description"), requested_vector
                )
            )
            name_search_attempt = {
                "provider": "ena",
                "database": "INSDC",
                "request_kind": "name_search",
                "endpoint": search_endpoint,
                "status": "success",
                "attempts": search_attempt_count,
                "record_count": len(hits),
                "authoritative_hit_count": authoritative_hit_count,
                "metadata_result_limit": MAX_NAME_SEARCH_METADATA_RESULTS,
                "exact_record_fetch_limit": MAX_NAME_SEARCH_RECORD_FETCHES,
                "truncated": bool(search_truncated),
                "metadata_response_sha256": search_response_sha256,
                "metadata_identity_claim": (
                    "unique_exact_description"
                    if unique_exact_metadata_claim
                    else None
                ),
                "identity_proof": None,
            }
            provider_attempts.append(name_search_attempt)
            for discovery_rank, hit in enumerate(hits, start=1):
                discovered_accession = str(hit.get("accession") or "").strip()
                try:
                    text, endpoint, attempts = fetcher(
                        discovered_accession,
                        timeout=min(timeout, MAX_NAME_SEARCH_TIMEOUT_SECONDS),
                        retries=1,
                    )
                    fetched = _parse_embl(
                        text,
                        accession=discovered_accession,
                        endpoint=endpoint,
                    )
                    if official_provider_failed and active_provider_binding is not None:
                        _apply_official_provider_identity_binding(
                            fetched,
                            active_provider_binding,
                        )
                    fetched["selection_method"] = "ena_name_search"
                    fetched["discovery_rank"] = discovery_rank
                    exact_identity_for_hit = (
                        unique_exact_metadata_claim
                        and _descriptions_match_exactly(
                            hit.get("description"), requested_vector
                        )
                        and _descriptions_match_exactly(
                            fetched.get("name"), requested_vector
                        )
                        and fetched.get("eligible") is True
                        and fetched.get("full_record") is True
                        and fetched.get("partial") is False
                        and fetched.get("topology") == "circular"
                    )
                    if exact_identity_for_hit:
                        name_search_attempt["identity_proof"] = (
                            "unique_exact_complete_circular_record"
                        )
                    fetched["match"] = {
                        "kind": (
                            "authoritative_exact_name"
                            if exact_identity_for_hit
                            else "name_search_candidate"
                        ),
                        "matched_alias": (
                            str(hit.get("description") or "").strip() or None
                        ),
                    }
                    fetched["required_confirmations"] = (
                        []
                        if exact_identity_for_hit
                        else fetched.get("required_confirmations")
                        or ["name_search_identity"]
                    )
                    fetched["provenance"].update(
                        {
                            "discovery_provider": "ena",
                            "discovery_database": "INSDC",
                            "discovery_request_kind": "name_search",
                            "discovery_endpoint": search_endpoint,
                            "discovery_query_name": requested_vector,
                            "discovery_description": str(
                                hit.get("description") or ""
                            ).strip(),
                            "discovery_mol_type": str(
                                hit.get("mol_type") or ""
                            ).strip(),
                            "authoritative_search_hit_count": (
                                authoritative_hit_count
                            ),
                            "discovery_response_sha256": search_response_sha256,
                            "discovery_rank": discovery_rank,
                            "unique_exact_identity_proof": (
                                "unique_exact_complete_circular_record"
                                if exact_identity_for_hit
                                else None
                            ),
                        }
                    )
                    declared_length = hit.get("base_count")
                    if declared_length not in (None, ""):
                        try:
                            if int(declared_length) != fetched["length_bp"]:
                                fetched["eligible"] = False
                                fetched["exclusion_reason"] = (
                                    "name_search_declared_length_mismatch"
                                )
                        except (TypeError, ValueError):
                            fetched["eligible"] = False
                            fetched["exclusion_reason"] = (
                                "name_search_declared_length_invalid"
                            )
                    candidates.append(fetched)
                    provider_attempts.append(
                        {
                            "provider": "ena",
                            "database": "INSDC",
                            "request_kind": "name_search_exact_record",
                            "discovered_accession": discovered_accession,
                            "endpoint": endpoint,
                            "status": "success",
                            "attempts": attempts,
                            "record_count": 1,
                        }
                    )
                except ProviderFetchError as exc:
                    failure = exc.payload()
                    failure.update(
                        {
                            "request_kind": "name_search_exact_record",
                            "discovered_accession": discovered_accession,
                        }
                    )
                    provider_attempts.append(failure)
                except SourceError as exc:
                    attempted_endpoint = (
                        f"{ENA_EMBL_BASE}/"
                        f"{urllib.parse.quote(discovered_accession, safe='._-')}"
                        "?download=true"
                    )
                    provider_attempts.append(
                        {
                            "provider": "ena",
                            "database": "INSDC",
                            "request_kind": "name_search_exact_record",
                            "discovered_accession": discovered_accession,
                            "endpoint": attempted_endpoint,
                            "status": "invalid_record",
                            "error_type": exc.error_type,
                            "attempts": 1,
                            "retryable": False,
                        }
                    )
        except ProviderFetchError as exc:
            provider_attempts.append(exc.payload())
        except (SourceError, TypeError, ValueError) as exc:
            provider_attempts.append(
                {
                    "provider": "ena",
                    "database": "INSDC",
                    "request_kind": "name_search",
                    "endpoint": ENA_EBI_SEARCH,
                    "status": "unavailable",
                    "error_type": getattr(
                        exc, "error_type", "invalid_provider_response"
                    ),
                    "attempts": 1,
                    "retryable": False,
                }
            )
        finally:
            completed_source_ids.add("ena_name_search")

    has_exact_accession = any(
        candidate.get("eligible")
        and (candidate.get("match") or {}).get("kind") == "exact_accession"
        for candidate in candidates
    )
    should_fetch_exact_accession = bool(
        accession
        and ACCESSION_RE.fullmatch(accession)
        and not has_exact_accession
        and not no_network
    )
    if should_fetch_exact_accession:
        try:
            text, endpoint, attempts = fetcher(accession, timeout=timeout, retries=2)
            fetched = _parse_embl(text, accession=accession, endpoint=endpoint)
            _assess_match(fetched, requested_name=requested_vector, accession=accession)
            candidates.append(fetched)
            provider_attempts.append(
                {
                    "provider": "ena",
                    "database": "INSDC",
                    "request_kind": "exact_accession",
                    "endpoint": endpoint,
                    "status": "success",
                    "attempts": attempts,
                    "record_count": 1,
                }
            )
        except ProviderFetchError as exc:
            provider_attempts.append(exc.payload())
        except SourceError as exc:
            provider_attempts.append(
                {
                    "provider": "ena",
                    "database": "INSDC",
                    "request_kind": "exact_accession",
                    "status": "invalid_record",
                    "error_type": exc.error_type,
                    "attempts": 1,
                    "retryable": False,
                }
            )
        finally:
            completed_source_ids.add("ena_exact_accession")

    merged = _merge_candidates(candidates)
    eligible = [candidate for candidate in merged if candidate.get("eligible")]
    recommended_name_candidate = next(
        (
            candidate
            for candidate in eligible
            if candidate.get("selection_method") == "ena_name_search"
            and candidate.get("topology") == "circular"
            and candidate.get("full_record") is True
            and candidate.get("partial") is False
        ),
        None,
    )
    exact_matches = [
        candidate
        for candidate in eligible
        if (candidate.get("match") or {}).get("kind")
        in (
            {"exact_accession"}
            if accession
            else {
                "explicit_file",
                "exact_name_or_alias",
                "authoritative_exact_name",
                "explicit_workspace_artifact",
            }
        )
    ]
    selected: dict[str, Any] | None = None
    selection_method = ""
    if selected_candidate_id:
        selected = next(
            (
                candidate
                for candidate in eligible
                if candidate.get("candidate_id") == selected_candidate_id
            ),
            None,
        )
        if selected is not None:
            selection_method = "selected_candidate_id"
    elif len(exact_matches) == 1 and not exact_matches[0].get("required_confirmations"):
        selected = exact_matches[0]
        match_kind = str((selected.get("match") or {}).get("kind"))
        selection_method = {
            "explicit_file": "explicit_vector_file",
            "exact_accession": "exact_insdc_accession",
            "exact_name_or_alias": (
                "exact_official_provider_catalog"
                if selected.get("selection_method") == "official_provider_catalog"
                else "unique_exact_name_or_alias"
            ),
            "authoritative_exact_name": "unique_authoritative_name_search",
            "explicit_workspace_artifact": "explicit_workspace_artifact",
        }[match_kind]

    requested = {
        "name": requested_vector or None,
        "accession": accession or None,
        "provider_catalog_record_id": provider_catalog_record_id or None,
        "expected_provider_catalog_sha256": (
            expected_provider_catalog_sha256 or None
        ),
        "expected_file_sha256": expected_file_sha256 or None,
        "expected_sequence_sha256": expected_sequence_sha256 or None,
        "expected_canonical_circular_sha256": (
            expected_canonical_circular_sha256 or None
        ),
        "expected_junction_profile_id": expected_junction_profile_id or None,
    }
    input_interaction: dict[str, Any] | None = None
    input_contract: dict[str, str] | None = None
    if selected is not None:
        result = {
            "schema_version": RESOLVED_SCHEMA,
            "status": "success",
            "resolution_state": "resolved",
            "requested_vector": requested,
            "selected_record": _selected_record(selected, method=selection_method),
            "candidate_count": len(merged),
            "provider_attempts": provider_attempts,
            "source_errors": source_errors,
        }
        review = {
            "schema_version": REVIEW_SCHEMA,
            "review_type": (
                input_interaction["review_type"]
                if input_interaction is not None
                else "vector_selection"
            ),
            "decision": "not_required",
            "question": None,
            "requested_vector": requested,
            "selected_candidate": _candidate_summary(selected),
            "candidates": [_candidate_summary(candidate) for candidate in merged],
            "actions": [],
        }
    else:
        unavailable = any(item.get("status") == "unavailable" for item in provider_attempts)
        if selected_candidate_id:
            state = "selected_candidate_unavailable"
            status = "requires_review" if eligible else "requires_input"
            question = "The selected vector candidate is unavailable or no longer eligible. Choose one current exact record."
        elif eligible:
            state = "candidate_selection_required"
            status = "requires_review"
            question = "Select the exact full-length vector record to use for junction and homology-arm design."
        elif official_provider_failed:
            state = "provider_binding_failed"
            status = "requires_input"
            question = (
                "The catalog-bound provider record could not be verified. Retry the "
                "same source or provide an exact record matching the frozen vector hashes."
            )
        elif unavailable:
            state = "sources_unavailable"
            status = "requires_input"
            question = "The assigned sequence provider is unavailable. Retry it or use another exact source without changing the requested vector."
        else:
            state = "exact_source_required"
            status = "requires_input"
            question = "Provide an exact vector accession, full-length FASTA/GenBank/SnapGene record, or configured catalog source."
        configured_source_ids = {
            item["source_id"] for item in configured_source_plan
        }
        attempted_source_ids = sorted(
            configured_source_ids.intersection(completed_source_ids)
        )
        remaining_source_ids = sorted(
            configured_source_ids - set(attempted_source_ids)
        )
        effective_suppressed_source_ids = sorted(
            configured_source_ids.intersection(suppressed_source_ids)
        )
        configuration_errors = [
            {
                "source": item.get("source"),
                "error_type": item.get("error_type"),
            }
            for item in source_errors
            if isinstance(item, dict)
            and item.get("source_type") == "official_provider_catalog"
        ]

        def aggregate_source_outcome(source_id: str) -> str:
            request_kinds = {
                "official_provider_catalog": {
                    "snapgene_detail",
                    "snapgene_download",
                },
                "ena_name_search": {
                    "name_search",
                    "name_search_exact_record",
                },
                "ena_exact_accession": {"exact_accession"},
            }[source_id]
            matching_attempts = [
                item
                for item in provider_attempts
                if isinstance(item, dict)
                and str(item.get("request_kind") or "") in request_kinds
            ]
            statuses = {
                str(item.get("status") or "").strip().lower()
                for item in matching_attempts
            }
            if "unavailable" in statuses:
                return "unavailable"
            if statuses.intersection({"invalid_record", "error", "failed"}):
                return "invalid_record"
            if source_id == "ena_name_search":
                metadata_attempt = next(
                    (
                        item
                        for item in matching_attempts
                        if item.get("request_kind") == "name_search"
                        and item.get("status") == "success"
                    ),
                    None,
                )
                if metadata_attempt is not None:
                    authoritative_count = metadata_attempt.get(
                        "authoritative_hit_count"
                    )
                    retained_count = metadata_attempt.get("record_count")
                    if (
                        metadata_attempt.get("truncated") is True
                        or not isinstance(authoritative_count, int)
                        or authoritative_count < 0
                        or authoritative_count != retained_count
                    ):
                        return "incomplete_result_set"
            if statuses.intersection({"success", "response_received"}):
                return "no_match"
            return "unsupported"

        terminal_outcomes = [
            {
                "source_id": source_id,
                "outcome": aggregate_source_outcome(source_id),
            }
            for source_id in attempted_source_ids
        ]
        allowed_terminal_outcomes = {
            "no_match",
            "unavailable",
            "invalid_record",
        }
        identity_basis_valid = bool(
            identity_basis in {"frozen_recommendation_handoff", "explicit_query"}
            and (
                not provider_catalog_record_id
                or identity_basis == "frozen_recommendation_handoff"
            )
        )
        source_exhaustion_complete = bool(
            configured_source_ids
            and not remaining_source_ids
            and not effective_suppressed_source_ids
            and not configuration_errors
            and not eligible
            and identity_basis_valid
            and set(attempted_source_ids) == configured_source_ids
            and all(
                item["outcome"] in allowed_terminal_outcomes
                for item in terminal_outcomes
            )
            and state
            in {
                "provider_binding_failed",
                "sources_unavailable",
                "exact_source_required",
            }
        )
        source_exhaustion = {
            "schema_version": "vector_source_exhaustion.v1",
            "complete": source_exhaustion_complete,
            "identity_basis": identity_basis,
            "local_evidence_checked": True,
            "configured_sources": configured_source_plan,
            "configured_source_ids": sorted(configured_source_ids),
            "attempted_source_ids": attempted_source_ids,
            "remaining_source_ids": remaining_source_ids,
            "suppressed_source_ids": effective_suppressed_source_ids,
            "configuration_errors": configuration_errors,
            "terminal_outcomes": terminal_outcomes,
            "eligible_candidate_count": len(eligible),
            "provider_attempt_count": len(provider_attempts),
            "resolution_state": state,
        }
        result = {
            "schema_version": RESOLVED_SCHEMA,
            "status": status,
            "resolution_state": state,
            "requested_vector": requested,
            "selected_record": None,
            "candidate_count": len(merged),
            "candidates": [_candidate_summary(candidate) for candidate in merged],
            "provider_attempts": provider_attempts,
            "source_errors": source_errors,
            "decision_owner": (
                "user" if eligible or source_exhaustion_complete else "agent"
            ),
            "fallback_allowed": source_exhaustion_complete,
            "retryable": not source_exhaustion_complete,
            "source_exhaustion": source_exhaustion,
            "missing_fields": [] if eligible else ["exact_vector_sequence_source"],
        }
        if status == "requires_input" and source_exhaustion_complete:
            input_interaction, input_contract = _input_contract_interaction(
                "exhausted_exact_vector_source"
            )
            result.update(
                {
                    "review_type": "input_required",
                    "input_contract_required": True,
                    "input_contract_id": input_contract["contract_id"],
                    "input_contract": input_contract,
                }
            )
        actions: list[dict[str, Any]] = []
        selection_interaction: dict[str, Any] | None = None
        selection_contract: dict[str, str] | None = None
        if source_exhaustion_complete:
            actions = json.loads(json.dumps(input_interaction["actions"]))
        elif unavailable:
            actions.append(
                {
                    "id": "recover_exact_provider",
                    "label": "Retry the assigned sequence provider or use another exact source",
                    "decision_owner": "agent",
                }
            )
        if eligible:
            selection_interaction, selection_contract = (
                _selection_contract_interaction()
            )
        if (
            not source_exhaustion_complete
            and requested_vector
            and not accession
            and not eligible
        ):
            actions.append(
                {
                    "id": "clarify_vector_name",
                    "label": "Clarify the exact vector name or provide an accession",
                    "required_fields": ["requested_vector"],
                }
            )
        review = {
            "schema_version": REVIEW_SCHEMA,
            "review_type": "vector_selection",
            "decision": status,
            "question": (
                input_interaction["summary"]
                if input_interaction is not None
                else selection_interaction["summary"]
                if selection_interaction is not None
                else question
            ),
            "reasoning": (
                input_interaction["reasoning"]
                if input_interaction is not None
                else selection_interaction["reasoning"]
                if selection_interaction is not None
                else None
            ),
            "requested_vector": requested,
            "selection_required": bool(eligible),
            "allow_other": True,
            "candidates": [_candidate_summary(candidate) for candidate in merged],
            "recommended_candidate_id": (
                recommended_name_candidate.get("candidate_id")
                if recommended_name_candidate
                else None
            ),
            "recommendation_basis": (
                "bounded_provider_rank"
                if recommended_name_candidate
                else None
            ),
            "actions": actions,
            "source_outcome": state,
            "decision_owner": result["decision_owner"],
            "fallback_allowed": result["fallback_allowed"],
            "source_exhaustion": source_exhaustion,
            "provider_attempts": provider_attempts,
            "source_errors": source_errors,
        }
        if input_contract is not None:
            review.update(
                {
                    "input_contract_required": True,
                    "input_contract_id": input_contract["contract_id"],
                    "input_contract": input_contract,
                }
            )
        if selection_contract is not None:
            selection_binding = {
                "review_contract_required": True,
                "review_contract_id": selection_contract["contract_id"],
                "review_contract": selection_contract,
                "interaction_contract": selection_contract,
            }
            review.update(selection_binding)
            result.update(selection_binding)

    candidate_payload = {
        "schema_version": CANDIDATES_SCHEMA,
        "status": result["status"],
        "resolution_state": result["resolution_state"],
        "requested_vector": requested,
        "candidates": merged,
        "provider_attempts": provider_attempts,
        "source_errors": source_errors,
    }
    return result, candidate_payload, review


def _artifact(
    path: Path,
    role: str,
    schema_version: str | None = None,
    *,
    semantic_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    artifact: dict[str, Any] = {
        "role": role,
        "path": str(path.expanduser().resolve()),
        "sha256": _sha256_file(path.expanduser().resolve()),
    }
    if schema_version:
        artifact["schema_version"] = schema_version
    if semantic_payload is not None:
        artifact["payload_sha256"] = _payload_sha256(semantic_payload)
    return artifact


def _context_token(value: Any, *, field: str) -> str:
    """Normalize one explicit workflow-context value without inventing it."""

    text = str(value or "").strip().casefold()
    token = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    if not token:
        raise SourceDecisionError(f"{field}_required")
    if len(token) > 128:
        raise SourceDecisionError(f"{field}_too_long")
    return token


def _build_explicit_source_decision(
    *,
    result: dict[str, Any],
    resolved_vector_path: Path,
    vector_files: Iterable[Path],
    expression_host: str,
    use_case: str,
) -> dict[str, Any]:
    """Bind one direct uploaded vector to a deterministic design-route decision.

    This artifact is intentionally separate from ``vector_recommendation.v1``.
    The uploaded file bytes are the vector identity evidence; its display label
    is contextual metadata and is never treated as a sequence lookup key.
    """

    declared_files = [Path(item).expanduser().resolve() for item in vector_files]
    if len(declared_files) != 1:
        raise SourceDecisionError("exactly_one_vector_file_required")
    declared_file = declared_files[0]
    if not declared_file.is_file():
        raise SourceDecisionError("declared_vector_file_missing")

    if (
        result.get("schema_version") != RESOLVED_SCHEMA
        or result.get("status") != "success"
        or result.get("resolution_state") != "resolved"
    ):
        raise SourceDecisionError("resolved_vector_not_ready")
    selected = result.get("selected_record")
    if not isinstance(selected, dict):
        raise SourceDecisionError("selected_record_missing")
    selection = selected.get("selection")
    if not isinstance(selection, dict):
        raise SourceDecisionError("selected_record_selection_missing")
    if (
        selection.get("method") != "explicit_vector_file"
        or selection.get("explicit") is not True
    ):
        raise SourceDecisionError("selected_record_not_direct_upload")
    if selected.get("topology") != "circular":
        raise SourceDecisionError("uploaded_vector_topology_not_circular")
    if selected.get("full_record") is not True or selected.get("partial") is not False:
        raise SourceDecisionError("uploaded_vector_not_full_length")

    selected_source_path = Path(str(selected.get("source_path") or "")).expanduser().resolve()
    if selected_source_path != declared_file:
        raise SourceDecisionError("selected_record_source_path_mismatch")
    actual_file_sha256 = _sha256_file(declared_file)
    if selected.get("source_file_sha256") != actual_file_sha256:
        raise SourceDecisionError("uploaded_vector_file_sha256_mismatch")

    sequence = str(selected.get("sequence") or "")
    normalized_sequence, invalid, ambiguous = _normalize_sequence(sequence)
    if not normalized_sequence or invalid or ambiguous:
        raise SourceDecisionError("uploaded_vector_sequence_invalid")
    if int(selected.get("length_bp") or 0) != len(normalized_sequence):
        raise SourceDecisionError("uploaded_vector_length_mismatch")
    sequence_sha256 = _sha256_sequence(normalized_sequence)
    if selected.get("sequence_sha256") != sequence_sha256:
        raise SourceDecisionError("uploaded_vector_sequence_sha256_mismatch")
    canonical_circular_sha256 = _sha256_sequence(
        _canonical_circular_sequence(normalized_sequence)
    )
    if selected.get("canonical_circular_sha256") != canonical_circular_sha256:
        raise SourceDecisionError("uploaded_vector_canonical_sha256_mismatch")

    provenance = selected.get("provenance")
    if not isinstance(provenance, dict):
        raise SourceDecisionError("uploaded_vector_provenance_missing")
    if provenance.get("provider") != "uploaded_file":
        raise SourceDecisionError("uploaded_vector_provenance_invalid")

    resolved_vector_path = resolved_vector_path.expanduser().resolve()
    if not resolved_vector_path.is_file():
        raise SourceDecisionError("resolved_vector_artifact_missing")
    try:
        persisted_result = json.loads(resolved_vector_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SourceDecisionError("resolved_vector_artifact_invalid") from exc
    if persisted_result != result:
        raise SourceDecisionError("resolved_vector_artifact_payload_mismatch")

    requested = result.get("requested_vector")
    requested = requested if isinstance(requested, dict) else {}
    declared_label = requested.get("name") or None
    resolved_name = str(selected.get("name") or "").strip()
    if not resolved_name:
        raise SourceDecisionError("resolved_vector_name_missing")

    return {
        "schema_version": SOURCE_DECISION_SCHEMA,
        "status": "ready_for_design",
        "source_route": "explicit_exact_artifact",
        "recommendation_used": False,
        "selection_required": False,
        "decision_owner": "user",
        "query": {
            "expression_host": _context_token(
                expression_host, field="expression_host"
            ),
            "use_case": _context_token(use_case, field="use_case"),
            "requested_vector": declared_label,
        },
        "declared_artifact": {
            "source_kind": "user_upload",
            "path": str(declared_file),
            "sha256": actual_file_sha256,
        },
        "resolved_vector_binding": {
            "schema_version": RESOLVED_SCHEMA,
            "path": str(resolved_vector_path),
            "sha256": _sha256_file(resolved_vector_path),
            "payload_sha256": _payload_sha256(result),
        },
        "selected_source": {
            "candidate_id": selected.get("candidate_id"),
            "id": selected.get("id"),
            "name": resolved_name,
            "accession": selected.get("accession"),
            "length_bp": len(normalized_sequence),
            "topology": "circular",
            "source_format": selected.get("source_format"),
            "source_path": str(selected_source_path),
            "source_file_sha256": actual_file_sha256,
            "sequence_sha256": sequence_sha256,
            "canonical_circular_sha256": canonical_circular_sha256,
            "full_record": True,
            "partial": False,
            "selection_method": "explicit_vector_file",
            "provenance_provider": "uploaded_file",
            "provider_record_id": provenance.get("provider_record_id"),
        },
        "label_binding": {
            "declared_label": declared_label,
            "resolved_name": resolved_name,
            "match_basis": "explicit_uploaded_sequence_artifact",
        },
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requested-vector", default="", help="Requested vector name; used only for exact name/alias matching")
    parser.add_argument("--accession", default="", help="Exact INSDC accession")
    parser.add_argument("--vector-file", action="append", default=[], help="Uploaded exact FASTA/GenBank/SnapGene; repeatable")
    parser.add_argument("--workspace-artifact", action="append", default=[], help="Explicit prior vector artifact or manifest; repeatable")
    parser.add_argument("--provider-response", action="append", default=[], help="Saved provider JSON response; repeatable")
    parser.add_argument("--catalog", action="append", default=[], help="Configured vector_sequence_catalog.v1; repeatable")
    parser.add_argument(
        "--official-provider-catalog",
        action="append",
        default=[],
        help=(
            "Configured vector_recommendation_catalog.v1 with exact official "
            "provider bindings; repeatable"
        ),
    )
    parser.add_argument(
        "--disable-official-provider-catalog",
        action="store_true",
        help="Disable the bundled exact official-provider catalog",
    )
    parser.add_argument(
        "--provider-catalog-record-id",
        default="",
        help="Exact catalog record ID selected by vector-recommendation",
    )
    parser.add_argument(
        "--expected-provider-catalog-sha256",
        default="",
        help="Frozen provider catalog artifact SHA-256 from the recommendation handoff",
    )
    parser.add_argument(
        "--expected-file-sha256",
        default="",
        help=(
            "Server-verified hash for one direct --vector-file when no provider "
            "pins are supplied; otherwise the frozen provider .dna hash"
        ),
    )
    parser.add_argument(
        "--expected-sequence-sha256",
        default="",
        help="Frozen raw-orientation sequence SHA-256 from the recommendation handoff",
    )
    parser.add_argument(
        "--expected-canonical-circular-sha256",
        default="",
        help="Frozen canonical circular sequence SHA-256 from the recommendation handoff",
    )
    parser.add_argument(
        "--expected-junction-profile-id",
        default="",
        help="Frozen junction profile lookup ID from the recommendation handoff",
    )
    parser.add_argument("--selected-candidate-id", default="", help="Candidate ID selected from a prior review")
    parser.add_argument("--topology", choices=["unknown", "circular", "linear"], default="unknown", help="Independent topology assertion, mainly for FASTA")
    parser.add_argument(
        "--no-network",
        action="store_true",
        help="Disable all SnapGene and ENA provider requests",
    )
    parser.add_argument(
        "--disable-name-search",
        action="store_true",
        help="Disable ENA metadata discovery by requested vector name while retaining exact-accession fetches",
    )
    parser.add_argument("--request-timeout-seconds", type=int, default=12)
    parser.add_argument("--output", required=True, help="resolved_vector.v1 output path")
    parser.add_argument("--output-fasta", required=True, help="Normalized selected vector FASTA path")
    parser.add_argument("--output-candidates", required=True, help="vector_candidates.v1 output path")
    parser.add_argument("--output-review-payload", required=True, help="vector_selection_review.v1 output path")
    parser.add_argument(
        "--expression-host",
        default="",
        help=(
            "Confirmed expression host for an explicit uploaded-vector source "
            "decision; requires --output-source-decision"
        ),
    )
    parser.add_argument(
        "--use-case",
        default="",
        help=(
            "Confirmed construct use for an explicit uploaded-vector source "
            "decision; requires --output-source-decision"
        ),
    )
    parser.add_argument(
        "--output-source-decision",
        default="",
        help=(
            "Optional vector_source_decision.v1 output for one direct, "
            "full-length circular --vector-file"
        ),
    )
    return parser


def main() -> int:
    parser = _parser()
    args = parser.parse_args()
    source_decision_context_supplied = bool(
        args.expression_host or args.use_case or args.output_source_decision
    )
    if source_decision_context_supplied and not (
        args.expression_host and args.use_case and args.output_source_decision
    ):
        parser.error(
            "--expression-host, --use-case, and --output-source-decision must "
            "be supplied together"
        )
    provider_catalogs = [Path(item) for item in args.official_provider_catalog]
    if not provider_catalogs and not args.disable_official_provider_catalog:
        provider_catalogs = [DEFAULT_OFFICIAL_PROVIDER_CATALOG]
    vector_files = [Path(item) for item in args.vector_file]
    result, candidates, review = resolve_vector(
        requested_vector=args.requested_vector,
        accession=args.accession,
        vector_files=vector_files,
        workspace_artifacts=[Path(item) for item in args.workspace_artifact],
        provider_responses=[Path(item) for item in args.provider_response],
        catalogs=[Path(item) for item in args.catalog],
        provider_catalogs=provider_catalogs,
        provider_catalog_record_id=args.provider_catalog_record_id,
        expected_provider_catalog_sha256=args.expected_provider_catalog_sha256,
        expected_file_sha256=args.expected_file_sha256,
        expected_sequence_sha256=args.expected_sequence_sha256,
        expected_canonical_circular_sha256=(
            args.expected_canonical_circular_sha256
        ),
        expected_junction_profile_id=args.expected_junction_profile_id,
        selected_candidate_id=args.selected_candidate_id,
        topology=args.topology,
        no_network=args.no_network,
        disable_name_search=args.disable_name_search,
        timeout=max(1, min(args.request_timeout_seconds, 30)),
    )
    output = Path(args.output)
    output_fasta = Path(args.output_fasta)
    output_candidates = Path(args.output_candidates)
    output_review = Path(args.output_review_payload)
    _write_json(output, result)
    _write_json(output_candidates, candidates)
    _write_json(output_review, review)
    source_decision: dict[str, Any] | None = None
    output_source_decision = (
        Path(args.output_source_decision) if args.output_source_decision else None
    )
    if output_source_decision is not None:
        try:
            source_decision = _build_explicit_source_decision(
                result=result,
                resolved_vector_path=output,
                vector_files=vector_files,
                expression_host=args.expression_host,
                use_case=args.use_case,
            )
        except SourceDecisionError as exc:
            # Clear an output from an earlier successful invocation before the
            # current command fails closed.
            _atomic_write(output_source_decision, "")
            raise SystemExit(f"vector_source_decision_error:{exc}") from exc
        _write_json(output_source_decision, source_decision)
    selected = result.get("selected_record")
    if isinstance(selected, dict):
        safe_id = re.sub(r"[^A-Za-z0-9_.:+-]+", "_", str(selected.get("id") or "resolved_vector"))
        _atomic_write(output_fasta, f">{safe_id}\n{_wrap_fasta(selected['sequence'])}\n")
    else:
        # Atomically clear a stale sequence from an earlier successful run.
        _atomic_write(output_fasta, "")

    artifacts = [
        _artifact(
            output,
            "resolved_vector",
            RESOLVED_SCHEMA,
            semantic_payload=result,
        ),
        _artifact(
            output_candidates,
            "vector_candidates",
            CANDIDATES_SCHEMA,
            semantic_payload=candidates,
        ),
        _artifact(
            output_review,
            "vector_selection_review",
            REVIEW_SCHEMA,
            semantic_payload=review,
        ),
    ]
    if isinstance(selected, dict):
        artifacts.append(_artifact(output_fasta, "vector_reference_fasta"))
    if source_decision is not None and output_source_decision is not None:
        artifacts.append(
            _artifact(
                output_source_decision,
                "vector_source_decision",
                SOURCE_DECISION_SCHEMA,
                semantic_payload=source_decision,
            )
        )
    selected_summary = None
    if isinstance(selected, dict):
        selected_summary = {
            key: selected.get(key)
            for key in (
                "candidate_id",
                "id",
                "name",
                "accession",
                "length_bp",
                "topology",
                "source_format",
                "source_path",
                "source_file_sha256",
                "sequence_sha256",
                "canonical_circular_sha256",
                "selection",
            )
            if selected.get(key) not in (None, "", [], {})
        }
    if isinstance(selected, dict):
        summary = (
            "Resolved one exact "
            f"{selected.get('topology') or 'unknown-topology'} vector record "
            f"({selected.get('length_bp')} bp)."
        )
    elif result["resolution_state"] == "candidate_selection_required":
        summary = "Multiple non-equivalent exact vector records require selection."
    elif result["resolution_state"] == "sources_unavailable":
        summary = "Exact vector sources are temporarily unavailable; local evidence can still be supplied."
    elif result["resolution_state"] == "provider_binding_failed":
        summary = "The frozen provider binding was not verified; no alternate sequence was substituted."
    else:
        summary = "An exact sequence-bearing vector source is still required."
    stdout = {
        "status": result["status"],
        "review_type": result.get("review_type")
        or ("vector_selection" if result["status"] == "requires_review" else None),
        "summary": summary,
        "resolution_state": result["resolution_state"],
        # Keep recovery ownership visible to the runtime.  Without these fields
        # a requires_input result is flattened into a generic user interrupt,
        # even when the assigned autonomous skill chain owns the missing exact
        # vector artifact.
        "decision_owner": result.get("decision_owner"),
        "missing_fields": list(result.get("missing_fields") or []),
        "fallback_allowed": bool(result.get("fallback_allowed", False)),
        "retryable": bool(result.get("retryable", False)),
        "source_exhaustion": result.get("source_exhaustion"),
        "review": review if result["status"] in {"requires_review", "requires_input"} else None,
        "selected_record": selected_summary,
        "source_decision": (
            {
                "schema_version": SOURCE_DECISION_SCHEMA,
                "status": source_decision["status"],
                "source_route": source_decision["source_route"],
                "recommendation_used": source_decision["recommendation_used"],
                "selection_required": source_decision["selection_required"],
                "decision_owner": source_decision["decision_owner"],
                "query": source_decision["query"],
                "resolved_vector_binding": source_decision[
                    "resolved_vector_binding"
                ],
            }
            if source_decision is not None
            else None
        ),
        "output_files": {
            "resolved_vector": str(output.expanduser().resolve()),
            "reference_fasta": str(output_fasta.expanduser().resolve()) if selected else None,
            "candidates": str(output_candidates.expanduser().resolve()),
            "review_payload": str(output_review.expanduser().resolve()),
            "source_decision": (
                str(output_source_decision.expanduser().resolve())
                if source_decision is not None and output_source_decision is not None
                else None
            ),
        },
        "output_artifacts": artifacts,
    }
    for key in (
        "input_contract_required",
        "input_contract_id",
        "input_contract",
        "review_contract_required",
        "review_contract_id",
        "review_contract",
        "interaction_contract",
    ):
        if key in result:
            stdout[key] = result[key]
    print(json.dumps(stdout, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
