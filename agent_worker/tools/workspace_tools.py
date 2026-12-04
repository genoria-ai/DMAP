"""Planner-visible read-only workspace tool schemas.

The actual execution is handled in ``agent_worker.nodes.planner_tools`` so the
tools can enforce session ownership and return compact, prompt-safe evidence.
"""

from langchain_core.tools import tool


@tool
def list_workspace_files() -> str:
    """List files in the current session workspace.

    Returns:
        A read-only inventory of visible session files, including relative path,
        size, and artifact type.
    """
    raise NotImplementedError(
        "list_workspace_files is a planner stateful tool, execution happens in nodes layer"
    )


@tool
def inspect_workspace_file(path: str, max_bytes: int = 1000000) -> str:
    """Read a safe summary of one file in the current session workspace.

    Args:
        path: Workspace-relative path or a `/home/user/bucket/...` path.
        max_bytes: Maximum number of bytes to read. The tool returns a summary,
            not a large verbatim excerpt.

    Returns:
        A read-only evidence summary, such as FASTA record count, sequence type,
        length, GC content, JSON keys, or CSV headers.
    """
    raise NotImplementedError(
        "inspect_workspace_file is a planner stateful tool, execution happens in nodes layer"
    )
