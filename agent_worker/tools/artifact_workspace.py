"""Artifact Workspace collaboration tools."""

from __future__ import annotations

import json

from langchain_core.tools import tool


@tool
def propose_artifact_revision(
    artifact_id: str,
    proposed_content: str,
    summary: str,
    base_revision: int | None = None,
    affected_sections: list[str] | None = None,
) -> str:
    """Propose a complete new artifact body for user diff review.

    The tool does not save or overwrite files. The frontend receives the
    proposal, shows a diff in Artifact Workspace, and the user explicitly saves
    a new revision after accepting it.
    """

    return json.dumps(
        {
            "status": "proposal_ready",
            "artifact_id": artifact_id,
            "base_revision": base_revision,
            "proposed_content": proposed_content,
            "summary": summary,
            "edit_source": "agent_chat",
            "affected_sections": affected_sections or [],
        },
        ensure_ascii=False,
    )
