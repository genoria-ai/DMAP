"""Evidence contracts for evidence-backed DNA assembly strategy design."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


EvidenceSourceType = Literal[
    "paper",
    "patent",
    "textbook",
    "guideline",
    "vendor_manual",
    "expert_rule",
    "scikg_node",
    "experiment_result",
]
EvidenceLevel = Literal["A", "B", "C", "D"]
EvidenceStatus = Literal["active", "deprecated", "conflicted", "draft"]
ClaimType = Literal[
    "parameter_range",
    "method_boundary",
    "risk_factor",
    "failure_mode",
    "optimization_action",
    "protocol_parameter",
    "method_support",
]


class SequenceLengthApplicability(BaseModel):
    min: int = 0
    max: int | None = None


class EvidenceApplicability(BaseModel):
    sequence_length_bp: SequenceLengthApplicability = Field(
        default_factory=SequenceLengthApplicability
    )
    assembly_methods: list[str] = Field(default_factory=list)
    organisms: list[str] = Field(default_factory=list)
    kits: list[str] = Field(default_factory=list)


class EvidenceClaim(BaseModel):
    schema_version: str = "evidence_claim.v1"
    claim_id: str
    evidence_id: str
    claim_type: ClaimType
    claim_text: str
    structured_value: dict[str, Any] = Field(default_factory=dict)
    conditions: dict[str, Any] = Field(default_factory=dict)
    supports_decisions: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    requires_expert_review: bool = False


class EvidenceRecord(BaseModel):
    schema_version: str = "evidence_record.v1"
    evidence_id: str
    source_type: EvidenceSourceType
    source_id: str
    title: str
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    version: str | None = None
    url: str | None = None
    storage_key: str | None = None
    method_tags: list[str] = Field(default_factory=list)
    claim_tags: list[str] = Field(default_factory=list)
    evidence_level: EvidenceLevel
    reliability_score: float = Field(ge=0.0, le=1.0)
    applicability: EvidenceApplicability = Field(default_factory=EvidenceApplicability)
    retrieved_at: str
    curated_by: Literal["system", "expert", "imported"] = "system"
    status: EvidenceStatus = "active"
    claims: list[EvidenceClaim] = Field(default_factory=list)

    @field_validator("claims")
    @classmethod
    def _claims_match_record(cls, claims: list[EvidenceClaim], info):
        evidence_id = (info.data or {}).get("evidence_id")
        if evidence_id:
            for claim in claims:
                if claim.evidence_id != evidence_id:
                    raise ValueError("claim.evidence_id must match record.evidence_id")
        return claims


class StrategyCitation(BaseModel):
    evidence_id: str
    claim_ids: list[str] = Field(default_factory=list)
    evidence_level: EvidenceLevel
    citation_label: str
    decision_support: list[str] = Field(default_factory=list)


class EvidencePack(BaseModel):
    schema_version: str = "evidence_pack.v1"
    evidence_pack_id: str
    query_context: dict[str, Any]
    included_evidence_ids: list[str]
    claims_used: list[str]
    missing_evidence: list[str] = Field(default_factory=list)
    citations: list[StrategyCitation] = Field(default_factory=list)
    generated_at: str

    @property
    def allows_ordering(self) -> bool:
        return bool(self.included_evidence_ids) and not self.missing_evidence


class DifficultyReport(BaseModel):
    schema_version: str = "difficulty_report.v1"
    gene_id: str
    gene_length_bp: int
    gc_fraction: float = Field(ge=0.0, le=1.0)
    max_homopolymer_bp: int
    repeat_risk: str
    difficulty_grade: Literal["L1", "L2", "L3", "L4"]
    method_boundary: dict[str, Any]
    expert_review_points: list[str] = Field(default_factory=list)
    evidence_claim_ids: list[str] = Field(default_factory=list)


class EvidenceGate(BaseModel):
    schema_version: str = "evidence_gate.v1"
    allows_ordering: bool
    allows_device_execution: bool
    reason: str
    missing_evidence: list[str] = Field(default_factory=list)
    minimum_required_level: EvidenceLevel = "C"
