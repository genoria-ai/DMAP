"""Contracts for uploaded biological inputs and derived inventories.

These models are intentionally pure data contracts. Parsers, validators, and
agent tools can produce or consume them, but this module must not import worker,
API, database, or storage code.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


class InputContractModel(BaseModel):
    """Base model for uploaded-input contracts."""

    model_config = ConfigDict(extra="forbid")


class UploadedFileKind(str, Enum):
    """Coarse file type detected from extension and content."""

    FASTA = "fasta"
    CSV = "csv"
    XLSX = "xlsx"
    MARKDOWN = "markdown"
    TEXT = "text"
    PDF = "pdf"
    JSON = "json"
    UNKNOWN = "unknown"


class SequenceKind(str, Enum):
    """Biological sequence class inferred from content."""

    DNA = "dna"
    RNA = "rna"
    PROTEIN = "protein"
    OLIGO = "oligo"
    MIXED = "mixed"
    UNKNOWN = "unknown"


class InputConfidence(str, Enum):
    """Confidence for parser-derived facts."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    UNKNOWN = "unknown"


class InputSemanticRole(str, Enum):
    """A model-authored role for one observed input fact.

    Structural parsers never assign these roles.  They are applied only after
    the uploaded-input-inspection Skill has interpreted the facts in the
    context of the current user request.
    """

    TARGET_SEQUENCE = "target_sequence"
    OLIGO_SEQUENCE = "oligo_sequence"
    CONTEXT_ONLY = "context_only"


class OligoDirection(str, Enum):
    """Oligo orientation when the source format provides it."""

    FORWARD = "forward"
    REVERSE = "reverse"
    UNKNOWN = "unknown"


class OligoValidationStatus(str, Enum):
    """Overall status for a pre-split oligo set."""

    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"
    ERROR = "error"


class OligoFindingSeverity(str, Enum):
    """Severity for oligo validation findings."""

    INFO = "info"
    WARN = "warn"
    ERROR = "error"
    BLOCKER = "blocker"


class InputLengthSummary(InputContractModel):
    """Exact length statistics for a set of observed values."""

    count: int = Field(ge=0)
    total: int = Field(ge=0)
    minimum: Optional[int] = Field(default=None, ge=0)
    maximum: Optional[int] = Field(default=None, ge=0)
    mean: Optional[float] = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_empty_summary(self) -> "InputLengthSummary":
        if self.count == 0:
            if self.total != 0 or self.minimum is not None or self.maximum is not None:
                raise ValueError("empty length summaries cannot contain extrema")
            return self
        if self.minimum is None or self.maximum is None or self.mean is None:
            raise ValueError("non-empty length summaries require extrema and mean")
        if self.minimum > self.maximum:
            raise ValueError("length summary minimum cannot exceed maximum")
        return self


class AlphabetContentSummary(InputContractModel):
    """Content-only character facts with no biological-role interpretation."""

    character_count: int = Field(ge=0)
    letter_count: int = Field(ge=0)
    whitespace_count: int = Field(ge=0)
    other_character_count: int = Field(ge=0)
    normalized_letters: str = ""
    alphabet_symbols: list[str] = Field(default_factory=list)
    compatible_alphabets: list[
        Literal["dna_iupac", "rna_iupac", "protein_letters"]
    ] = Field(default_factory=list)


class InputFieldFact(InputContractModel):
    """One verbatim field observed by a structural input parser."""

    field_fact_id: str = Field(min_length=1)
    column_name: str = Field(min_length=1)
    value: str
    value_length: int = Field(ge=0)
    content: AlphabetContentSummary


class InputRecordFact(InputContractModel):
    """One source record without a target/oligo semantic assignment."""

    record_fact_id: str = Field(min_length=1)
    record_index: int = Field(ge=1)
    label: Optional[str] = None
    source_sheet: Optional[str] = None
    source_row: Optional[int] = Field(default=None, ge=1)
    fields: list[InputFieldFact] = Field(default_factory=list)


class InputColumnFact(InputContractModel):
    """Objective tabular statistics for one verbatim source column."""

    column_fact_id: str = Field(min_length=1)
    column_name: str = Field(min_length=1)
    position: int = Field(ge=0)
    non_empty_count: int = Field(ge=0)
    distinct_value_count: int = Field(ge=0)
    value_lengths: InputLengthSummary
    letter_lengths: InputLengthSummary
    compatible_alphabet_counts: dict[str, int] = Field(default_factory=dict)


class UploadedFileStructuralFacts(InputContractModel):
    """Parser observations that deliberately contain no scientific role."""

    schema_version: Literal["uploaded_file_structural_facts.v1"] = (
        "uploaded_file_structural_facts.v1"
    )
    file_fact_id: str = Field(min_length=1)
    parser_id: str = Field(min_length=1)
    observed_format: str = Field(min_length=1)
    encoding: Optional[str] = None
    records: list[InputRecordFact] = Field(default_factory=list)
    columns: list[InputColumnFact] = Field(default_factory=list)
    record_value_lengths: InputLengthSummary


class InputSemanticContractRef(InputContractModel):
    """Exact Skill contract used to validate model-authored assignments."""

    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class InputSemanticAssignment(InputContractModel):
    """One contextual role assignment authored by the Agent under a Skill."""

    assignment_id: str = Field(min_length=1)
    source_key: str = Field(min_length=1)
    fact_id: str = Field(
        min_length=1,
        description="Exact primary fact ID from the inspected source. target_sequence and oligo_sequence require a sequence field_fact_id, not a file_fact_id or record_fact_id. context_only may reference a file or record fact.",
    )
    semantic_role: InputSemanticRole
    group_id: Optional[str] = None
    display_name: Optional[str] = None
    target_id: Optional[str] = None
    sequence_kind: SequenceKind = SequenceKind.UNKNOWN
    direction: OligoDirection = OligoDirection.UNKNOWN
    evidence_fact_ids: list[str] = Field(min_length=1)
    rationale: str = Field(min_length=1)
    confidence: InputConfidence

    @model_validator(mode="after")
    def validate_role_fields(self) -> "InputSemanticAssignment":
        if self.confidence == InputConfidence.UNKNOWN:
            raise ValueError("semantic assignments require an explicit confidence")
        if self.semantic_role in {
            InputSemanticRole.TARGET_SEQUENCE,
            InputSemanticRole.OLIGO_SEQUENCE,
        }:
            if not str(self.display_name or "").strip():
                raise ValueError("sequence assignments require display_name")
            if self.sequence_kind == SequenceKind.UNKNOWN:
                raise ValueError("sequence assignments require sequence_kind")
        return self


class InputSemanticAssignments(InputContractModel):
    """Hash-bound contextual interpretation submitted after fact extraction."""

    schema_version: Literal["uploaded_input_semantic_assignments.v1"] = (
        "uploaded_input_semantic_assignments.v1"
    )
    contract_ref: InputSemanticContractRef
    assignments: list[InputSemanticAssignment] = Field(min_length=1)


class UploadedInputFactsRequest(InputContractModel):
    """A read position bound to a worker-produced structural inventory."""

    inventory_path: str = Field(min_length=1)
    expected_inventory_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_key: str = Field(default="", description="Exact source key from the catalog; empty reads the source catalog.")
    cursor: str | None = Field(default=None, max_length=256, description="Opaque next_cursor or value_cursor from the same snapshot and source. Omit for the first page.")


class InputInventoryProducer(InputContractModel):
    """Typed provenance for structural extraction or semantic materialization."""

    schema_version: Literal["input_inventory_producer.v1"] = (
        "input_inventory_producer.v1"
    )
    producer_kind: Literal["runtime_structural_parser", "skill_semantic_materializer"]
    producer_id: str = Field(min_length=1)
    skill_name: Optional[str] = None
    contract_ref: Optional[InputSemanticContractRef] = None
    assignments_sha256: Optional[str] = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$"
    )

    @model_validator(mode="after")
    def validate_skill_binding(self) -> "InputInventoryProducer":
        if self.producer_kind == "skill_semantic_materializer":
            if not self.skill_name or self.contract_ref is None or not self.assignments_sha256:
                raise ValueError("semantic materializers require Skill and assignment bindings")
        return self


class UploadedFileClassification(InputContractModel):
    """Machine-readable facts about one uploaded file."""

    classification_id: str = Field(default_factory=lambda: _new_id("file_class"))
    source_key: str = Field(min_length=1)
    file_name: str = Field(min_length=1)
    file_kind: UploadedFileKind = UploadedFileKind.UNKNOWN
    sequence_kind: SequenceKind = SequenceKind.UNKNOWN
    content_type: Optional[str] = None
    size_bytes: Optional[int] = Field(default=None, ge=0)
    sheet_names: list[str] = Field(default_factory=list)
    detected_columns: list[str] = Field(default_factory=list)
    record_count: Optional[int] = Field(default=None, ge=0)
    confidence: InputConfidence = InputConfidence.UNKNOWN
    parser: Optional[str] = None
    structural_facts: Optional[UploadedFileStructuralFacts] = None
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TargetCandidate(InputContractModel):
    """One target sequence or database/search candidate."""

    target_id: str = Field(default_factory=lambda: _new_id("target"))
    name: str = Field(min_length=1)
    source: Literal["uploaded_file", "database", "manual", "derived", "unknown"] = "unknown"
    source_key: Optional[str] = None
    source_record_id: Optional[str] = None
    sequence: Optional[str] = None
    sequence_kind: SequenceKind = SequenceKind.UNKNOWN
    length_bp: Optional[int] = Field(default=None, ge=0)
    accession: Optional[str] = None
    organism: Optional[str] = None
    confidence: InputConfidence = InputConfidence.UNKNOWN
    evidence: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def infer_length_from_sequence(self) -> "TargetCandidate":
        if self.sequence and self.length_bp is None:
            self.length_bp = len("".join(self.sequence.split()))
        return self


class TargetSet(InputContractModel):
    """A grouped set of possible targets for downstream planning."""

    target_set_id: str = Field(default_factory=lambda: _new_id("target_set"))
    name: str = Field(default="targets", min_length=1)
    candidates: list[TargetCandidate] = Field(default_factory=list)
    selected_target_id: Optional[str] = None
    requires_user_selection: bool = False
    source_keys: list[str] = Field(default_factory=list)
    empty_result_reason: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_selection(self) -> "TargetSet":
        if self.selected_target_id:
            candidate_ids = {candidate.target_id for candidate in self.candidates}
            if self.selected_target_id not in candidate_ids:
                raise ValueError("selected_target_id must reference a candidate")
        if not self.candidates and not self.empty_result_reason:
            raise ValueError("empty target sets must provide empty_result_reason")
        return self


class OligoRecord(InputContractModel):
    """One oligo row from FASTA/CSV/XLSX/manual input."""

    oligo_id: str = Field(min_length=1)
    sequence: str = Field(min_length=1)
    target_id: Optional[str] = None
    set_id: Optional[str] = None
    direction: OligoDirection = OligoDirection.UNKNOWN
    order_index: Optional[int] = Field(default=None, ge=0)
    source_key: Optional[str] = None
    source_sheet: Optional[str] = None
    source_row: Optional[int] = Field(default=None, ge=1)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def normalize_sequence(self) -> "OligoRecord":
        self.sequence = "".join(self.sequence.split()).upper()
        return self


class OligoSet(InputContractModel):
    """A pre-split or system-designed oligo set."""

    oligo_set_id: str = Field(default_factory=lambda: _new_id("oligo_set"))
    name: str = Field(min_length=1)
    target_id: Optional[str] = None
    source_key: Optional[str] = None
    assembly_method: Optional[str] = None
    records: list[OligoRecord] = Field(min_length=1)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def fill_record_set_ids(self) -> "OligoSet":
        for record in self.records:
            if record.set_id is None:
                record.set_id = self.oligo_set_id
            elif record.set_id != self.oligo_set_id:
                raise ValueError("oligo record set_id must match oligo_set_id")
        return self


class OligoValidationFinding(InputContractModel):
    """One structured problem or note from oligo validation."""

    finding_id: str = Field(default_factory=lambda: _new_id("oligo_finding"))
    severity: OligoFindingSeverity
    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    oligo_id: Optional[str] = None
    target_id: Optional[str] = None
    evidence: list[str] = Field(default_factory=list)
    suggested_fix: Optional[str] = None


class OligoValidationReport(InputContractModel):
    """Validation result for a pre-split oligo set."""

    report_id: str = Field(default_factory=lambda: _new_id("oligo_validation"))
    oligo_set_id: str = Field(min_length=1)
    status: OligoValidationStatus
    summary: str = Field(min_length=1)
    metrics: dict[str, Any] = Field(default_factory=dict)
    findings: list[OligoValidationFinding] = Field(default_factory=list)
    recommended_action: Literal[
        "accept_as_is",
        "repair_minor",
        "redesign_split",
        "request_user_input",
        "reject",
    ]
    recommended_oligo_set: Optional[OligoSet] = None
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_status_vs_findings(self) -> "OligoValidationReport":
        has_blocker = any(
            finding.severity == OligoFindingSeverity.BLOCKER
            for finding in self.findings
        )
        if has_blocker and self.status == OligoValidationStatus.PASS:
            raise ValueError("validation report with blocker findings cannot pass")
        return self


class OligoValidationBatchReport(InputContractModel):
    """Validation result for one or more pre-split oligo sets."""

    schema_version: Literal["oligo_validation_batch.v1"] = "oligo_validation_batch.v1"
    status: OligoValidationStatus
    summary: str = Field(min_length=1)
    reports: list[OligoValidationReport] = Field(default_factory=list)
    report_count: int = Field(ge=0)
    failed_oligo_set_ids: list[str] = Field(default_factory=list)
    warning_oligo_set_ids: list[str] = Field(default_factory=list)
    recommended_action: Literal[
        "accept_as_is",
        "repair_minor",
        "redesign_split",
        "request_user_input",
        "reject",
    ]
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_report_count(self) -> "OligoValidationBatchReport":
        if self.report_count != len(self.reports):
            raise ValueError("report_count must match reports length")
        if self.status == OligoValidationStatus.PASS and self.failed_oligo_set_ids:
            raise ValueError("passing batch report cannot include failed oligo sets")
        return self


class InputInventory(InputContractModel):
    """Session/run-level inventory of uploaded inputs and derived facts."""

    inventory_id: str = Field(default_factory=lambda: _new_id("input_inventory"))
    schema_version: str = "input_inventory.v2"
    session_id: Optional[UUID] = None
    run_id: Optional[UUID] = None
    user_id: Optional[UUID] = None
    created_at: datetime = Field(default_factory=_utc_now)
    semantic_status: Literal[
        "requires_semantic_classification", "semantically_classified"
    ] = "requires_semantic_classification"
    producer: InputInventoryProducer = Field(
        default_factory=lambda: InputInventoryProducer(
            producer_kind="runtime_structural_parser",
            producer_id="agent_worker.input_inventory_parser.structural.v1",
        )
    )
    semantic_assignments: Optional[InputSemanticAssignments] = None
    uploaded_files: list[UploadedFileClassification] = Field(default_factory=list)
    target_sets: list[TargetSet] = Field(default_factory=list)
    oligo_sets: list[OligoSet] = Field(default_factory=list)
    oligo_validation_reports: list[OligoValidationReport] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def requires_user_selection(self) -> bool:
        return any(target_set.requires_user_selection for target_set in self.target_sets)

    @model_validator(mode="after")
    def require_some_inventory_content(self) -> "InputInventory":
        if not (self.uploaded_files or self.target_sets or self.oligo_sets):
            raise ValueError("input inventory must contain uploaded files, targets, or oligo sets")
        return self
