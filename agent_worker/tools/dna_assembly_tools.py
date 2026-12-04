"""Legacy AlphaTool delivery compatibility tool."""

from langchain_core.tools import tool


@tool
def deliver_to_alphatool_device(
    protocol_path: str = "output_protocol.json",
    script_path: str = "",
    endpoint: str = "",
) -> str:
    """Support legacy AlphaTool plans while remaining offline-only.

    The product does not connect to physical devices or access ``endpoint``.
    The automation chain may only generate and validate an offline export
    bundle. For historical checkpoints, the nodes layer returns
    ``no_device/demo_only`` when this tool is invoked.

    Args:
        protocol_path: Workspace path to ``output_protocol.json``.
        script_path: Optional workspace path to the AlphaTool script.
        endpoint: Compatibility field; ignored and never contacted.

    Returns:
        Structured ``no_device`` / ``demo_only`` JSON with
        ``network_attempted=false``.
    """
    raise NotImplementedError(
        "deliver_to_alphatool_device is a stateful tool, execution happens in nodes layer"
    )
