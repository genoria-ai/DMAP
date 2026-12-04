"""Minimal sequence identity and legacy-adaptation contracts.

The contract records the identity of the sequence that a downstream tool
actually consumes.  It deliberately models only the adjacent source/derivation
edge; it is not a global provenance graph.
"""

from __future__ import annotations

import hashlib
import re
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from contracts.input_inventory import SequenceKind


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def normalize_sequence(sequence: str) -> str:
    """Return the canonical representation used for length and hashing."""

    return re.sub(r"\s+", "", str(sequence or "")).upper()


def normalize_sha256(value: str | None) -> str:
    """Normalize a raw or ``sha256:``-prefixed digest."""

    digest = str(value or "").strip().lower()
    if digest.startswith("sha256:"):
        digest = digest.split(":", 1)[1]
    return digest


def sequence_sha256(sequence: str) -> str:
    """Hash a normalized biological sequence (hex digest, no prefix)."""

    return hashlib.sha256(normalize_sequence(sequence).encode("ascii")).hexdigest()


def sequence_facts(sequence: str) -> tuple[int, str]:
    """Return canonical ``(length, sha256)`` facts for a sequence."""

    normalized = normalize_sequence(sequence)
    return len(normalized), hashlib.sha256(normalized.encode("ascii")).hexdigest()


def reverse_complement(sequence: str) -> str:
    """Return an IUPAC-aware DNA reverse complement."""

    table = str.maketrans(
        "ACGTRYKMSWBDHVN",
        "TGCAYRMKSWVHDBN",
    )
    return normalize_sequence(sequence).translate(table)[::-1]


def _split_top_level(value: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    for index, char in enumerate(value):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                raise ValueError(f"invalid INSDC location: {value}")
        elif char == "," and depth == 0:
            parts.append(value[start:index])
            start = index + 1
    if depth != 0:
        raise ValueError(f"invalid INSDC location: {value}")
    parts.append(value[start:])
    return [part for part in parts if part]


def extract_insdc_location(parent_sequence: str, location: str) -> str:
    """Extract a small, deterministic subset of INSDC locations.

    Supported forms cover ordinary CDS annotations: ``start..end``, a single
    base, ``join(...)`` and ``complement(...)`` (including nested join/reverse
    cases). Coordinates are one-based and inclusive, as in GenBank/ENA.
    """

    parent = normalize_sequence(parent_sequence)
    expression = re.sub(r"[\s<>]", "", str(location or ""))
    if not expression:
        raise ValueError("location is required")

    lowered = expression.lower()
    if lowered.startswith("complement(") and expression.endswith(")"):
        return reverse_complement(extract_insdc_location(parent, expression[11:-1]))
    if (
        (lowered.startswith("join(") or lowered.startswith("order("))
        and expression.endswith(")")
    ):
        inner = expression[expression.index("(") + 1 : -1]
        return "".join(
            extract_insdc_location(parent, part)
            for part in _split_top_level(inner)
        )

    match = re.fullmatch(r"(\d+)(?:\.\.(\d+))?", expression)
    if not match:
        raise ValueError(f"unsupported INSDC location: {location}")
    start = int(match.group(1))
    end = int(match.group(2) or start)
    if start < 1 or end < start or end > len(parent):
        raise ValueError(
            f"location {location} is outside parent sequence length {len(parent)}"
        )
    return parent[start - 1 : end]


class SequenceIdentityModel(BaseModel):
    """Strict base model for sequence identity payloads."""

    model_config = ConfigDict(extra="forbid")


class SequenceRole(str, Enum):
    CDS = "cds"
    PROTEIN = "protein"
    WHOLE_RECORD = "whole_record"
    USER_PROVIDED = "user_provided"
    OPTIMIZED = "optimized_sequence"


class SourceRecordRole(str, Enum):
    FEATURE = "feature"
    WHOLE_RECORD = "whole_record"
    PROTEIN = "protein"
    USER_PROVIDED = "user_provided"
    UNKNOWN = "unknown"


class SelectedSequence(SequenceIdentityModel):
    kind: SequenceKind
    role: SequenceRole
    length: int = Field(gt=0)
    sha256: str

    @field_validator("sha256")
    @classmethod
    def validate_sha256(cls, value: str) -> str:
        digest = normalize_sha256(value)
        if not _SHA256_RE.fullmatch(digest):
            raise ValueError("sha256 must be a 64-character hexadecimal digest")
        return digest

    @model_validator(mode="after")
    def validate_kind_matches_role(self) -> "SelectedSequence":
        if self.role == SequenceRole.PROTEIN and self.kind != SequenceKind.PROTEIN:
            raise ValueError("role=protein requires kind=protein")
        if self.role in {SequenceRole.CDS, SequenceRole.OPTIMIZED} and self.kind != SequenceKind.DNA:
            raise ValueError(f"role={self.role.value} requires kind=dna")
        if self.role == SequenceRole.WHOLE_RECORD and self.kind not in {
            SequenceKind.DNA,
            SequenceKind.RNA,
        }:
            raise ValueError("role=whole_record requires kind=dna or kind=rna")
        return self


class SequenceSource(SequenceIdentityModel):
    database: str = Field(min_length=1)
    accession: str | None = None
    accession_version: str | None = None
    record_role: SourceRecordRole = SourceRecordRole.UNKNOWN

    @model_validator(mode="after")
    def validate_accession_version(self) -> "SequenceSource":
        if self.accession_version and not self.accession:
            raise ValueError("accession_version requires accession")
        if (
            self.accession_version
            and self.accession
            and self.accession_version != self.accession
            and not self.accession_version.startswith(f"{self.accession}.")
        ):
            raise ValueError("accession_version must version the declared accession")
        return self


class SequenceDerivation(SequenceIdentityModel):
    kind: Literal["extract_feature", "reverse_complement", "join"]
    parent_length: int = Field(gt=0)
    parent_sha256: str
    location: str | None = None
    strand: Literal[1, -1] | None = None
    transl_table: int | None = Field(default=None, gt=0)
    codon_start: Literal[1, 2, 3] | None = None

    @field_validator("parent_sha256")
    @classmethod
    def validate_parent_sha256(cls, value: str) -> str:
        digest = normalize_sha256(value)
        if not _SHA256_RE.fullmatch(digest):
            raise ValueError("parent_sha256 must be a 64-character hexadecimal digest")
        return digest

    @model_validator(mode="after")
    def require_feature_location(self) -> "SequenceDerivation":
        if self.kind == "extract_feature" and not str(self.location or "").strip():
            raise ValueError("extract_feature derivation requires a location")
        return self


class ProteinReference(SequenceIdentityModel):
    """Optional adjacent protein reference for a selected DNA/CDS."""

    database: str = Field(min_length=1)
    accession: str = Field(min_length=1)
    accession_version: str | None = None
    length: int = Field(gt=0)
    sha256: str

    @field_validator("sha256")
    @classmethod
    def validate_sha256(cls, value: str) -> str:
        digest = normalize_sha256(value)
        if not _SHA256_RE.fullmatch(digest):
            raise ValueError("sha256 must be a 64-character hexadecimal digest")
        return digest

    @model_validator(mode="after")
    def validate_accession_version(self) -> "ProteinReference":
        if (
            self.accession_version
            and self.accession_version != self.accession
            and not self.accession_version.startswith(f"{self.accession}.")
        ):
            raise ValueError("accession_version must version the declared accession")
        return self


class SequenceIdentityV3(SequenceIdentityModel):
    schema_version: Literal["sequence_identity.v3"] = "sequence_identity.v3"
    requested_target: str = Field(min_length=1)
    requested_variant: str = ""
    selected_sequence: SelectedSequence
    source: SequenceSource
    selection_status: Literal["pending", "approved", "not_required"] = "pending"
    requires_sequence_confirmation: bool = True
    warnings: list[str] = Field(default_factory=list)
    derivation: SequenceDerivation | None = None
    protein_reference: ProteinReference | None = None

    @field_validator("requested_target")
    @classmethod
    def normalize_requested_target(cls, value: str) -> str:
        target = str(value or "").strip()
        if not target:
            raise ValueError("requested_target must not be blank")
        return target

    @model_validator(mode="after")
    def prevent_whole_record_from_becoming_cds(self) -> "SequenceIdentityV3":
        confirmation_required = self.selection_status == "pending"
        if self.requires_sequence_confirmation != confirmation_required:
            raise ValueError(
                "selection_status and requires_sequence_confirmation are inconsistent: "
                "pending requires true; approved/not_required require false"
            )
        if (
            self.source.record_role == SourceRecordRole.WHOLE_RECORD
            and self.selected_sequence.role == SequenceRole.CDS
            and (
                self.derivation is None
                or self.derivation.kind != "extract_feature"
                or not str(self.derivation.location or "").strip()
            )
        ):
            raise ValueError(
                "a whole source record cannot be identified as a CDS without an "
                "explicit extraction derivation"
            )
        if (
            self.source.record_role == SourceRecordRole.PROTEIN
            and self.selected_sequence.role != SequenceRole.PROTEIN
        ):
            raise ValueError(
                "a protein source record must select a protein sequence; DNA must "
                "be represented by a downstream derivation/optimization artifact"
            )
        return self


class LegacyIdentityStatus(str, Enum):
    VERIFIED = "verified"
    INFERRED = "inferred"
    CONFLICT = "conflict"
    INSUFFICIENT = "insufficient"


class LegacyIdentityAssessment(SequenceIdentityModel):
    status: LegacyIdentityStatus
    identity: SequenceIdentityV3 | None = None
    warnings: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)


def _first(payload: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = payload.get(key)
        if value not in (None, ""):
            return value
    return None


def _legacy_record_role(payload: dict[str, Any], source_type: str) -> SourceRecordRole:
    explicit = _first(payload, "record_role", "source_record_role")
    if explicit:
        try:
            return SourceRecordRole(str(explicit))
        except ValueError:
            return SourceRecordRole.UNKNOWN
    normalized = source_type.strip().lower()
    source_database = str(
        _first(payload, "source_database", "database") or ""
    ).strip().lower()
    if normalized == "protein":
        return SourceRecordRole.PROTEIN
    if normalized in {"whole_record", "mrna", "rna", "genomic_dna", "nucleotide"}:
        return SourceRecordRole.WHOLE_RECORD
    if normalized in {"cds", "cds_candidate", "cds_feature"}:
        return SourceRecordRole.FEATURE
    if normalized in {"manual", "user_provided"}:
        return SourceRecordRole.USER_PROVIDED
    if not normalized or normalized == "unknown":
        if source_database in {"manual", "user", "user upload", "user_upload"}:
            return SourceRecordRole.USER_PROVIDED
    return SourceRecordRole.UNKNOWN


def _identity_from_v3_payload(payload: dict[str, Any]) -> SequenceIdentityV3:
    keys = {
        "schema_version",
        "requested_target",
        "requested_variant",
        "selected_sequence",
        "source",
        "selection_status",
        "requires_sequence_confirmation",
        "warnings",
        "derivation",
        "protein_reference",
    }
    return SequenceIdentityV3.model_validate(
        {key: payload[key] for key in keys if key in payload}
    )


def adapt_legacy_sequence_identity(
    payload: dict[str, Any],
    *,
    sequence: str | None = None,
    observed_accession: str | None = None,
) -> LegacyIdentityAssessment:
    """Adapt v1/v2 identity metadata and verify it against an actual sequence.

    ``verified`` requires a matching declared hash. ``inferred`` is the legacy
    compatibility path for one available sequence with no declared hash.
    Declared length/hash/accession mismatches are ``conflict`` and callers must
    fail closed. Metadata without an actual sequence is ``insufficient``.
    """

    warnings: list[str] = []
    conflicts: list[str] = []
    selected_payload = payload.get("selected_sequence")
    selected_payload = selected_payload if isinstance(selected_payload, dict) else {}
    source_payload = payload.get("source")
    source_payload = source_payload if isinstance(source_payload, dict) else {}

    actual = normalize_sequence(
        sequence
        or str(selected_payload.get("sequence") or "")
        or str(_first(payload, "sequence", "selected_sequence_value") or "")
    )
    expected_length = selected_payload.get("length")
    if expected_length in (None, ""):
        expected_length = _first(payload, "sequence_length", "length")
    expected_hash = selected_payload.get("sha256") or _first(
        payload,
        "sequence_sha256",
        "sequence_checksum",
    )
    expected_hash = normalize_sha256(str(expected_hash or ""))

    declared_accession = source_payload.get("accession") or _first(
        payload,
        "source_accession",
        "selected_accession",
        "accession",
    )
    if observed_accession and declared_accession:
        if str(observed_accession).strip() != str(declared_accession).strip():
            conflicts.append(
                f"accession_mismatch:expected_{declared_accession}:observed_{observed_accession}"
            )

    if actual:
        actual_length, actual_hash = sequence_facts(actual)
        if expected_length not in (None, ""):
            try:
                declared_length = int(expected_length)
            except (TypeError, ValueError):
                conflicts.append(f"invalid_declared_length:{expected_length}")
            else:
                if declared_length != actual_length:
                    conflicts.append(
                        f"length_mismatch:expected_{declared_length}:observed_{actual_length}"
                    )
        if expected_hash:
            if not _SHA256_RE.fullmatch(expected_hash):
                conflicts.append(f"invalid_declared_sha256:{expected_hash}")
            elif expected_hash != actual_hash:
                conflicts.append(
                    f"sha256_mismatch:expected_{expected_hash}:observed_{actual_hash}"
                )
    else:
        actual_length = 0
        actual_hash = ""

    if conflicts:
        return LegacyIdentityAssessment(
            status=LegacyIdentityStatus.CONFLICT,
            warnings=warnings,
            conflicts=conflicts,
        )

    try:
        if payload.get("schema_version") == "sequence_identity.v3":
            identity = _identity_from_v3_payload(payload)
        else:
            if not actual:
                return LegacyIdentityAssessment(
                    status=LegacyIdentityStatus.INSUFFICIENT,
                    warnings=["legacy_identity_has_no_actual_sequence"],
                )

            requested_target = str(
                _first(payload, "requested_target", "gene_id", "target") or ""
            ).strip()
            if not requested_target:
                return LegacyIdentityAssessment(
                    status=LegacyIdentityStatus.INSUFFICIENT,
                    warnings=["legacy_identity_has_no_requested_target"],
                )

            source_type = str(
                _first(payload, "source_sequence_type", "resolved_sequence_type")
                or "unknown"
            )
            record_role = _legacy_record_role(payload, source_type)
            if record_role == SourceRecordRole.UNKNOWN:
                return LegacyIdentityAssessment(
                    status=LegacyIdentityStatus.INSUFFICIENT,
                    warnings=["legacy_record_role_is_unknown"],
                )
            if record_role == SourceRecordRole.WHOLE_RECORD:
                role = SequenceRole.WHOLE_RECORD
                warnings.append("whole_record_not_promoted_to_cds")
            elif record_role == SourceRecordRole.PROTEIN:
                role = SequenceRole.PROTEIN
            elif record_role == SourceRecordRole.USER_PROVIDED:
                role = SequenceRole.USER_PROVIDED
            else:
                role = SequenceRole.CDS

            identity = SequenceIdentityV3(
                requested_target=requested_target,
                requested_variant=str(_first(payload, "requested_variant", "variant") or ""),
                selected_sequence=SelectedSequence(
                    kind=(
                        SequenceKind.PROTEIN
                        if role == SequenceRole.PROTEIN
                        else SequenceKind.DNA
                    ),
                    role=role,
                    length=actual_length,
                    sha256=actual_hash,
                ),
                source=SequenceSource(
                    database=str(
                        source_payload.get("database")
                        or _first(payload, "source_database", "database")
                        or "legacy"
                    ),
                    accession=(str(declared_accession) if declared_accession else None),
                    accession_version=source_payload.get("accession_version"),
                    record_role=record_role,
                ),
                selection_status=(
                    "approved"
                    if not bool(payload.get("requires_sequence_confirmation", True))
                    else "pending"
                ),
                requires_sequence_confirmation=bool(
                    payload.get("requires_sequence_confirmation", True)
                ),
                warnings=list(payload.get("identity_warnings") or []) + warnings,
            )
    except Exception as exc:  # Pydantic exposes useful, deterministic conflict text.
        return LegacyIdentityAssessment(
            status=LegacyIdentityStatus.CONFLICT,
            warnings=warnings,
            conflicts=[f"invalid_identity_contract:{exc}"],
        )

    if not actual:
        return LegacyIdentityAssessment(
            status=LegacyIdentityStatus.INSUFFICIENT,
            identity=identity,
            warnings=[*warnings, "identity_metadata_requires_actual_sequence"],
        )
    if expected_hash:
        status = LegacyIdentityStatus.VERIFIED
    else:
        status = LegacyIdentityStatus.INFERRED
        warnings.append("legacy_identity_hash_inferred_from_actual_sequence")
    return LegacyIdentityAssessment(
        status=status,
        identity=identity,
        warnings=warnings,
    )


__all__ = [
    "LegacyIdentityAssessment",
    "LegacyIdentityStatus",
    "ProteinReference",
    "SelectedSequence",
    "SequenceDerivation",
    "SequenceIdentityV3",
    "SequenceRole",
    "SequenceSource",
    "SourceRecordRole",
    "adapt_legacy_sequence_identity",
    "extract_insdc_location",
    "normalize_sequence",
    "normalize_sha256",
    "reverse_complement",
    "sequence_facts",
    "sequence_sha256",
]
