"""Registry contracts for productized v9 code-design harness resources."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field, model_validator

from contracts.enums import CodeDesignArtifactRole, CodeDesignStage


class CodeDesignHarnessResourceType(str, Enum):
    """Kinds of files that make up a stage harness."""

    CONTRACT = "contract"
    GUIDE = "guide"
    RUBRIC = "rubric"
    RULE = "rule"
    SCRIPT = "script"
    SDK_RESOURCE = "sdk_resource"
    TEMPLATE = "template"
    VALIDATOR = "validator"


class CodeDesignRegistryModel(BaseModel):
    """Base model for code-design registry contracts."""

    model_config = ConfigDict(extra="forbid")


class CodeDesignHarnessResource(CodeDesignRegistryModel):
    """One indexable file in the productized v9 harness."""

    resource_id: str = Field(min_length=1)
    stage: CodeDesignStage
    resource_type: CodeDesignHarnessResourceType
    path: str = Field(min_length=1)
    description: str = Field(min_length=1)
    required: bool = True
    artifact_role: CodeDesignArtifactRole | None = None
    command: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_path_is_product_resource(self) -> "CodeDesignHarnessResource":
        path = PurePosixPath(self.path)
        if path.is_absolute():
            raise ValueError("registry resource paths must be project-relative")
        if any(part == ".." for part in path.parts):
            raise ValueError("registry resource paths cannot traverse upward")
        if path.parts and path.parts[0] == "development_docs":
            raise ValueError("registry resources must not point at development_docs")
        if path.parts[:1] != ("skills",):
            raise ValueError("registry resources must point at productized skills/")
        return self


class CodeDesignHarnessStageRegistry(CodeDesignRegistryModel):
    """Registry entry for one isolated build/review stage."""

    stage: CodeDesignStage
    skill_name: str = Field(min_length=1)
    skill_path: str = Field(min_length=1)
    entrypoint: str = Field(min_length=1)
    resources: list[CodeDesignHarnessResource] = Field(default_factory=list)
    required_resource_types: list[CodeDesignHarnessResourceType] = Field(
        default_factory=lambda: [
            CodeDesignHarnessResourceType.CONTRACT,
            CodeDesignHarnessResourceType.RUBRIC,
            CodeDesignHarnessResourceType.TEMPLATE,
            CodeDesignHarnessResourceType.VALIDATOR,
        ]
    )

    @model_validator(mode="after")
    def validate_stage_registry(self) -> "CodeDesignHarnessStageRegistry":
        resource_ids = [resource.resource_id for resource in self.resources]
        if len(resource_ids) != len(set(resource_ids)):
            raise ValueError("stage registry contains duplicate resource_id values")

        for resource in self.resources:
            if resource.stage != self.stage:
                raise ValueError("stage registry resource stage must match registry stage")
            if not resource.path.startswith(f"skills/{self.skill_path}/"):
                raise ValueError("stage registry resources must live under skill_path")

        present_types = {resource.resource_type for resource in self.resources}
        missing = [
            resource_type.value
            for resource_type in self.required_resource_types
            if resource_type not in present_types
        ]
        if missing:
            raise ValueError(f"stage registry missing required resource types: {missing}")

        if self.entrypoint != f"skills/{self.skill_path}/SKILL.md":
            raise ValueError("entrypoint must point at the stage skill SKILL.md")

        return self


class CodeDesignHarnessRegistry(CodeDesignRegistryModel):
    """Complete v9 harness registry consumed by workers and tests."""

    registry_id: str = "cc2bio_protocol_code_v9"
    schema_version: str = "code_design.harness_registry.v1"
    generated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    source_root: str = "skills"
    stages: list[CodeDesignHarnessStageRegistry] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_registry(self) -> "CodeDesignHarnessRegistry":
        stages = [stage.stage for stage in self.stages]
        if len(stages) != len(set(stages)):
            raise ValueError("registry contains duplicate stage entries")

        missing = [
            stage.value
            for stage in CodeDesignStage
            if stage not in set(stages)
        ]
        if missing:
            raise ValueError(f"registry missing code-design stages: {missing}")

        if self.source_root != "skills":
            raise ValueError("code-design harness registry source_root must be skills")

        return self

    def get_stage(
        self, stage: CodeDesignStage
    ) -> CodeDesignHarnessStageRegistry | None:
        """Return the registry entry for one stage."""

        for stage_registry in self.stages:
            if stage_registry.stage == stage:
                return stage_registry
        return None

    def resources_for(
        self,
        stage: CodeDesignStage,
        resource_type: CodeDesignHarnessResourceType | None = None,
    ) -> list[CodeDesignHarnessResource]:
        """Return resources for one stage, optionally filtered by type."""

        stage_registry = self.get_stage(stage)
        if stage_registry is None:
            return []
        if resource_type is None:
            return list(stage_registry.resources)
        return [
            resource
            for resource in stage_registry.resources
            if resource.resource_type == resource_type
        ]


__all__ = [
    "CodeDesignHarnessRegistry",
    "CodeDesignHarnessResource",
    "CodeDesignHarnessResourceType",
    "CodeDesignHarnessStageRegistry",
]
