"""Compatibility accessors for the vector/frame machine contract.

The versioned skill manifest is the single source of truth.  This module keeps
the established Python API for validators and tests without maintaining a
second hard-coded phase definition.
"""

from __future__ import annotations

import copy
from typing import Any

from agent_worker.gene_assembly_phase_contract import (
    gene_assembly_phase_contract,
)


_VECTOR_PHASE = gene_assembly_phase_contract("vector-frame-validation")
if _VECTOR_PHASE is None:  # pragma: no cover - the loader fails closed first
    raise RuntimeError("vector_frame_phase_contract_missing")

VECTOR_FRAME_PHASE_SKILLS = tuple(_VECTOR_PHASE["skills"])


def vector_frame_command_contract() -> dict[str, Any]:
    """Return a defensive copy of the installed vector command contract."""

    contracts = _VECTOR_PHASE.get("command_contracts")
    contract = (
        contracts.get("vector_frame_command_contract")
        if isinstance(contracts, dict)
        else None
    )
    if not isinstance(contract, dict):
        raise RuntimeError("vector_frame_command_contract_missing")
    return copy.deepcopy(contract)


__all__ = ["VECTOR_FRAME_PHASE_SKILLS", "vector_frame_command_contract"]
