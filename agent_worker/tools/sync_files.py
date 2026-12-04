"""File-sync tool schemas for the workspace and sandbox execution view.

The worker's sandbox manager intercepts actual execution. In local AIO mode,
the persistent workspace normally lives in object storage, while
`/home/user/bucket` is the current session's local execution view. These tools
represent preparing input files and publishing output artifacts; the UI should
not present them as user-facing download or upload actions.
"""

import shutil
from pathlib import Path

from langchain_core.tools import tool
from loguru import logger

# Only shared directories exposed to the sandbox may participate in copy operations.
ALLOWED_ROOTS = [
    Path("/home/user/bucket"),
    Path("/home/user/workspace"),
]


def _is_safe_path(p: Path) -> bool:
    """Return whether the resolved path remains under an allowed root."""
    try:
        resolved = p.resolve()
        return any(
            resolved == root or resolved.is_relative_to(root)
            for root in ALLOWED_ROOTS
        )
    except (ValueError, OSError):
        return False


def _resolve_copy_destination(server_path: str, sandbox_path: str) -> Path:
    dst = Path(sandbox_path)
    src = Path(server_path)
    if not sandbox_path or sandbox_path.rstrip("/") in {
        "/home/user/bucket",
        "/home/user/workspace",
    }:
        if server_path.startswith(("/home/user/bucket/", "/home/user/workspace/")):
            return src
        return dst / src.name
    if sandbox_path.endswith("/"):
        return dst / src.name
    return dst


@tool
def download_file_from_server_to_sandbox(
    server_path: str,
    sandbox_path: str = "/home/user/bucket",
) -> str:
    """Prepare a persistent workspace file in the sandbox execution view.

    Args:
        server_path: Workspace/sandbox contract path, such as
            `/home/user/bucket/uploads/a.fa`.
        sandbox_path: Destination path in a sandbox-visible mount.

    Returns:
        Human-readable result text. Recoverable failures are returned as strings
        so the tool layer can report them explicitly to the agent.
    """
    src = Path(server_path)
    dst = _resolve_copy_destination(server_path, sandbox_path)

    if not _is_safe_path(dst):
        msg = f"Destination path not allowed: {sandbox_path}"
        logger.warning(msg)
        return msg

    if not src.exists():
        msg = f"Source file not found: {server_path}"
        logger.warning(msg)
        return msg

    if dst.is_dir():
        dst = dst / src.name

    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(src), str(dst))
    logger.info(f"Copied {src} → {dst}")
    return f"File copied to {dst}"


@tool
def upload_file_from_sandbox_to_server(
    sandbox_path: str,
    server_path: str = "",
) -> str:
    """Publish a sandbox artifact back to the persistent workspace.

    Args:
        sandbox_path: Source path in a sandbox-visible mount.
        server_path: Required destination path on the host.

    Returns:
        Human-readable text describing the successful copy or validation failure.
    """
    if not server_path:
        return "Error: server_path is required"

    src = Path(sandbox_path)
    dst = Path(server_path)

    if not _is_safe_path(src):
        msg = f"Source path not allowed: {sandbox_path}"
        logger.warning(msg)
        return msg

    if not src.exists():
        msg = f"Source file not found: {sandbox_path}"
        logger.warning(msg)
        return msg

    if dst.is_dir():
        dst = dst / src.name

    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(src), str(dst))
    logger.info(f"Copied {src} → {dst}")
    return f"File copied to {dst}"
