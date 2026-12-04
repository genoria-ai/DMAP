"""Loader for the productized v9 code-design harness registry."""

from __future__ import annotations

import json
from pathlib import Path

from contracts.code_design_registry import (
    CodeDesignHarnessRegistry,
    CodeDesignHarnessStageRegistry,
)
from contracts.enums import CodeDesignStage


DEFAULT_REGISTRY_PATH = Path(__file__).with_name("code-design-harness-registry.json")


def load_code_design_harness_registry(
    registry_path: str | Path | None = None,
) -> CodeDesignHarnessRegistry:
    """Load and validate the code-design harness registry from disk."""

    path = Path(registry_path) if registry_path is not None else DEFAULT_REGISTRY_PATH
    payload = json.loads(path.read_text(encoding="utf-8"))
    return CodeDesignHarnessRegistry.model_validate(payload)


def get_code_design_stage_harness(
    stage: CodeDesignStage,
    registry_path: str | Path | None = None,
) -> CodeDesignHarnessStageRegistry:
    """Return one stage harness or fail closed if the registry is incomplete."""

    registry = load_code_design_harness_registry(registry_path)
    stage_registry = registry.get_stage(stage)
    if stage_registry is None:
        raise KeyError(f"code-design harness stage not found: {stage.value}")
    return stage_registry


__all__ = [
    "DEFAULT_REGISTRY_PATH",
    "get_code_design_stage_harness",
    "load_code_design_harness_registry",
]
