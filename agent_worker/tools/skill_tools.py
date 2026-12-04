"""Schema definition for reading files from installed skill packages.

The worker node owns execution because skill files must be resolved inside the
session-level sandbox. This module defines only the model-visible public tool
contract.
"""

from langchain_core.tools import tool


@tool
def read_skill_file(skill_name: str, file_name: str = "SKILL.md") -> str:
    """Read one file from an installed skill directory.

    Args:
        skill_name: Skill name, for example `hla_engineering`.
        file_name: Relative path within the skill directory. Defaults to
            `SKILL.md`.

    Returns:
        Requested file contents. At runtime, the worker invokes this tool through
        a sandbox-aware node handler rather than calling this stub.
    """
    # This stub defines only the schema; execution occurs in the worker node layer.
    raise NotImplementedError(
        "read_skill_file is a stateful tool, execution happens in nodes layer"
    )
