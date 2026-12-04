---
name: pdf2md-mineru
description: Parse uploaded PDF documents with MinerU precise parsing. Use for PDF-to-Markdown, protocol PDF reading, summaries, tables, formulas, figures, and OCR-sensitive PDF extraction. Never use markitdown, pdfplumber, PyPDF2, pypdf, or shell PDF parsers for PDF content extraction.
metadata:
  required_secrets:
    - MINERU_API_TOKEN
  entry_artifacts:
    - source_pdf
  output_artifacts:
    - parsed_markdown
    - parse_manifest
    - page_map
    - content_blocks
  accepts_external: true
---

# MinerU PDF to Markdown

Use this skill whenever the user uploads a PDF and asks to read, extract, summarize, convert, or use its protocol/content.

## Hard Boundary

- PDF content extraction must go through the BioX backend MinerU precise parsing path.
- Do not use `markitdown`, `pdfplumber`, `PyPDF2`, `pypdf`, `pdftotext`, or ad hoc shell/Python PDF parsers for PDF text, table, formula, figure, or Markdown extraction.
- The MinerU token is backend-only. Never print it, request it from the user in chat, or pass it into sandbox commands.
- Do not ask the user to paste PDF text when the PDF is already uploaded.

## Workflow

1. Identify the session-relative PDF key from the uploaded files, for example `uploads/protocol.pdf`.
2. Call `request_document_parse` with that `source_key`.
3. The tool creates or reuses the MinerU parse job and waits through upload, parsing, download, and bundle registration.
4. If the tool returns `completed`, treat that as "bundle is ready", not as the user task being done. Call `read_document_parse_file` to read `full.md`, `content_list_v2.json`, `page_map.json`, or `parse_manifest.json` from the parse bundle before answering.
5. If the tool returns `failed`, report the parse job id/source key and failure reason. Do not switch to local PDF parsers.
6. Downstream protocol, SOP, code-design, or summary work should read `full.md`, `parse_manifest.json`, `page_map.json`, and structured block files from the parse bundle, not the original PDF bytes.

## Reading Parsed Content

Use the backend reader, not sandbox tools:

```text
read_document_parse_file(parse_job_id="<job id>", path="full.md", start=0, max_chars=20000)
```

For long documents, follow `truncated=true` with another call using `start=next_start`. Do not use `run_code`, `run_command`, `download_file_from_server_to_sandbox`, or local filesystem reads to inspect parse outputs.

For broad summaries or paper/protocol explanations, read enough of `full.md` to support the answer. Start at `0`; when `truncated=true`, continue with `next_start`. For table/formula/figure/page evidence, read the relevant slice of `content_list_v2.json` or `page_map.json`.

## Expected Bundle

MinerU parse bundles are session-scoped artifacts under:

```text
document_parses/{parse_job_id}/...
```

The stable outputs are:

- `full.md`: Markdown content for LLM reading and summaries.
- `content_list_v2.json`: structured content blocks including tables, figures, formulas, and page anchors.
- `middle.json`: MinerU intermediate representation for debugging and advanced extraction.
- `page_map.json`: source PDF page to Markdown/block mapping.
- `parse_manifest.json`: bundle index, provider metadata, source file, and quality report links.
- `images/`: images and figures referenced by Markdown/blocks.

## Completion Rules

- For pure read/summary tasks, no expert review is required.
- Do not stop after saying "MinerU parse completed" when the user asked to understand, summarize, or use the PDF content. Read the parsed artifact and answer the original request.
- For protocol-to-design or experiment-code generation, MinerU parsing is only the input preparation step; downstream design/SOP/code artifacts still need their normal validators and expert review gates.
- If MinerU fails, report the parse job id and failure reason. Do not silently fall back to local PDF parsers.
