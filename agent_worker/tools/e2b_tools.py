"""Schema-only definitions for sandbox execution tools."""

from langchain_core.tools import tool


@tool
def run_code(code: str, language: str = "python"):
    """Execute code in the session sandbox.

    This function defines only the tool schema. At runtime, the worker forwards
    the call to the session sandbox manager instead of executing this body.

    Args:
        code: Source code to execute.
        language: Execution language. The current sandbox implementation only
            supports Python, but the field remains for forward compatibility.

    Notes:
        The sandbox retains persistent session context, so repeated calls can
        reuse files and environment changes from earlier in the same `Run`.
        Place large temporary inputs in `/home/user/downloads/` and final
        user-facing artifacts in `/home/user/bucket/`.
    """
    pass  # Schema only


@tool
def run_command(command: str, timeout: int = 600) -> str:
    """Execute a shell command in the session sandbox.

    Args:
        command: Shell command to execute.
        timeout: Requested timeout in seconds.

    Notes:
        This function body is not executed directly. The worker intercepts the
        call and forwards it to the sandbox manager. Commands run from the
        session workspace. Keep large temporary artifacts in
        `/home/user/downloads/` and final user-facing results in
        `/home/user/bucket/`.
    """
    pass  # Schema only
