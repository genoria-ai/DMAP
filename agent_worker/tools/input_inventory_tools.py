"""Uploaded-input inspection tool schemas."""

from langchain_core.tools import tool
from contracts.input_inventory import InputSemanticAssignments, UploadedInputFactsRequest


@tool
def inspect_uploaded_inputs(
    paths: list[str],
    inventory_path: str = "input_inventory.json",
    semantic_assignments: InputSemanticAssignments | None = None,
) -> str:
    """Inspect uploads structurally, then apply Skill-bound semantic assignments.

    Args:
        paths: Session-relative source keys such as `uploads/a.fasta` or
            sandbox-style paths such as `/home/user/bucket/uploads/a.xlsx`.
        inventory_path: Safe generated output path for the `InputInventory`
            JSON. Defaults to `input_inventory.json`; custom paths must be
            relative JSON paths below `generated/`.
        semantic_assignments: Omit on the first call. After reading the returned
            structural facts, provide an `uploaded_input_semantic_assignments.v1`
            object bound to the exact returned Skill contract. The tool never
            infers target or oligo roles from filenames, columns, or lengths.

    Returns:
        JSON string containing status, inventory, the saved inventory path, and
        the semantic-contract binding. The first call returns
        `requires_semantic_classification`; a validated second call returns `ok`.
        Actual execution happens in the worker node so uploaded objects remain
        access-controlled by user/session.
    """
    raise NotImplementedError(
        "inspect_uploaded_inputs is a stateful tool, execution happens in nodes layer"
    )


@tool(args_schema=UploadedInputFactsRequest)
def read_uploaded_input_facts(
    inventory_path: str,
    expected_inventory_sha256: str,
    source_key: str = "",
    cursor: str | None = None,
) -> str:
    """Read exact, bounded upload facts without classifying or modifying them.

    Read the catalog with empty source_key, then every source's facts pages.
    Follow next_cursor until null; value_cursor reads an explicitly abbreviated
    value when its preview is insufficient. Each call checks current ownership,
    Run/Todo scope, snapshot hash, and original upload byte provenance.
    """
    raise NotImplementedError("read_uploaded_input_facts executes in the worker")
