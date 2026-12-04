"""Document parse tool schemas exposed to planner/executor LLMs.

The implementation is session-aware and lives in the worker node layer because
the tool must enforce current user/session ownership before creating jobs.
"""

from langchain_core.tools import tool


@tool
def request_document_parse(source_key: str, language_mode: str = "auto") -> str:
    """Create a MinerU precise parse job for a session-owned uploaded PDF.

    Args:
        source_key: Session-relative uploaded PDF key, for example
            `uploads/protocol.pdf`.
        language_mode: Internal language mode. Use `auto` unless the user
            explicitly requested a language.

    Returns:
        JSON text containing parse job id, provider, status, and storage prefix.
    """
    raise NotImplementedError(
        "request_document_parse is stateful; execution happens in nodes layer"
    )


@tool
def read_document_parse_file(
    parse_job_id: str = "",
    source_key: str = "",
    path: str = "full.md",
    start: int = 0,
    max_chars: int = 20000,
) -> str:
    """Read text from a completed MinerU parse bundle for the current session.

    Args:
        parse_job_id: Completed document parse job id returned by
            `request_document_parse`. Optional when `source_key` is provided.
        source_key: Session-relative uploaded PDF key, for example
            `uploads/protocol.pdf`; used to locate the latest completed parse
            job when `parse_job_id` is omitted.
        path: Bundle-relative file path such as `full.md`,
            `content_list_v2.json`, `page_map.json`, or `parse_manifest.json`.
        start: Character offset for reading large Markdown files.
        max_chars: Maximum characters to return. Use follow-up calls with
            `start=next_start` when the result is truncated.

    Returns:
        JSON text containing status, file metadata, a text slice, truncation
        metadata, and next_start when more content is available.
    """
    raise NotImplementedError(
        "read_document_parse_file is stateful; execution happens in nodes layer"
    )
