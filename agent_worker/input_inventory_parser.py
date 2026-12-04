"""Structural uploaded-input parsing for the InputInventory contract.

This module deliberately does not decide whether an observed value is a target,
an oligo, a primer, or an identifier. It records format and content facts only;
the uploaded-input-inspection Skill and the model provide contextual semantic
assignments in a separate, hash-bound step.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping
from xml.etree import ElementTree as ET

from agent_worker.structured_json import DuplicateJSONKeyError, unique_json_object
from contracts.input_inventory import (
    AlphabetContentSummary,
    InputColumnFact,
    InputConfidence,
    InputFieldFact,
    InputInventory,
    InputInventoryProducer,
    InputLengthSummary,
    InputRecordFact,
    SequenceKind,
    UploadedFileClassification,
    UploadedFileKind,
    UploadedFileStructuralFacts,
)


FASTA_SUFFIXES = {".fa", ".fasta", ".fna", ".ffn", ".faa", ".frn"}
CSV_SUFFIXES = {".csv", ".tsv"}
XLSX_SUFFIXES = {".xlsx"}
MARKDOWN_SUFFIXES = {".md", ".markdown"}
TEXT_SUFFIXES = {".txt", ".text"}
MAX_JSON_INPUT_BYTES = 1_000_000

_DNA_IUPAC = frozenset("ACGTNRYSWKMBDHV")
_RNA_IUPAC = frozenset("ACGUNRYSWKMBDHV")
_PROTEIN_LETTERS = frozenset("ACDEFGHIKLMNPQRSTVWYBXZJUO")
_STRUCTURAL_PARSER_ID = "agent_worker.input_inventory_parser.structural.v1"


@dataclass(frozen=True)
class UploadedInputBytes:
    """One uploaded object to parse."""

    source_key: str
    file_name: str
    data: bytes
    content_type: str | None = None
    sha256: str | None = None


@dataclass
class _ParsedFile:
    classification: UploadedFileClassification
    warnings: list[str]


def parse_uploaded_inputs(
    files: Iterable[UploadedInputBytes],
    *,
    session_id=None,
    run_id=None,
    user_id=None,
    producer_binding: Mapping[str, str] | None = None,
) -> InputInventory:
    """Extract objective structure and content facts from uploaded files.

    No target/oligo collections are created here. ``producer_binding`` is an
    optional exact path/SHA reference supplied by the stateful tool so the
    returned inventory states which Skill contract owns the next semantic step.
    """

    classifications: list[UploadedFileClassification] = []
    warnings: list[str] = []

    for item in files:
        parsed = _parse_one_file(item)
        classifications.append(parsed.classification)
        warnings.extend(parsed.warnings)

    producer_args: dict[str, object] = {
        "producer_kind": "runtime_structural_parser",
        "producer_id": _STRUCTURAL_PARSER_ID,
    }
    if producer_binding:
        producer_args["skill_name"] = "uploaded-input-inspection"
        producer_args["contract_ref"] = dict(producer_binding)

    return InputInventory(
        session_id=session_id,
        run_id=run_id,
        user_id=user_id,
        semantic_status="requires_semantic_classification",
        producer=InputInventoryProducer(**producer_args),
        uploaded_files=classifications,
        target_sets=[],
        oligo_sets=[],
        warnings=warnings,
    )


def _parse_one_file(item: UploadedInputBytes) -> _ParsedFile:
    file_kind = _kind_from_name(item.file_name)
    file_fact_id = _fact_prefix(item.source_key)
    observed_sha256 = "sha256:" + hashlib.sha256(item.data).hexdigest()
    declared_sha256 = str(item.sha256 or "").strip().lower()
    if declared_sha256 and not declared_sha256.startswith("sha256:"):
        declared_sha256 = "sha256:" + declared_sha256
    if declared_sha256 and declared_sha256 != observed_sha256:
        raise ValueError("uploaded input SHA-256 does not match its bytes")
    classification = UploadedFileClassification(
        source_key=item.source_key,
        file_name=item.file_name,
        file_kind=file_kind,
        content_type=item.content_type,
        size_bytes=len(item.data),
        confidence=InputConfidence.LOW,
        parser=_STRUCTURAL_PARSER_ID,
        metadata={
            "source_key": item.source_key,
            "source_file_sha256": observed_sha256,
            "source_size_bytes": len(item.data),
        },
    )
    warnings: list[str] = []

    try:
        if file_kind == UploadedFileKind.FASTA:
            text, encoding = _decode_text(item.data)
            records = _parse_fasta(text)
            classification.record_count = len(records)
            classification.sequence_kind = _combined_sequence_kind(
                sequence for _header, sequence in records
            )
            classification.confidence = (
                InputConfidence.HIGH if records else InputConfidence.LOW
            )
            classification.structural_facts = _fasta_facts(
                records,
                file_fact_id=file_fact_id,
                encoding=encoding,
                observed_format="fasta",
            )
        elif file_kind in {
            UploadedFileKind.CSV,
            UploadedFileKind.TEXT,
            UploadedFileKind.MARKDOWN,
        }:
            text, encoding = _decode_text(item.data)
            if text.lstrip().startswith(">"):
                records = _parse_fasta(text)
                classification.record_count = len(records)
                classification.sequence_kind = _combined_sequence_kind(
                    sequence for _header, sequence in records
                )
                classification.confidence = (
                    InputConfidence.HIGH if records else InputConfidence.LOW
                )
                classification.structural_facts = _fasta_facts(
                    records,
                    file_fact_id=file_fact_id,
                    encoding=encoding,
                    observed_format="fasta_text",
                )
            elif file_kind == UploadedFileKind.CSV:
                declared_columns, rows = _parse_delimited_text(text, item.file_name)
                classification.structural_facts = _tabular_facts(
                    rows,
                    file_fact_id=file_fact_id,
                    encoding=encoding,
                    observed_format=(
                        "tsv"
                        if Path(item.file_name).suffix.lower() == ".tsv"
                        else "csv"
                    ),
                    declared_columns=declared_columns,
                )
                classification.detected_columns = declared_columns
                classification.record_count = len(rows)
                classification.sequence_kind = SequenceKind.UNKNOWN
                classification.confidence = InputConfidence.HIGH
            else:
                classification.structural_facts = _text_facts(
                    text,
                    file_fact_id=file_fact_id,
                    encoding=encoding,
                    observed_format=file_kind.value,
                )
                classification.record_count = 1 if text else 0
                classification.sequence_kind = SequenceKind.UNKNOWN
                classification.confidence = InputConfidence.HIGH
        elif file_kind == UploadedFileKind.JSON:
            classification.structural_facts = _json_facts(item.data, file_fact_id)
            classification.record_count = 1
            classification.confidence = InputConfidence.HIGH
        elif file_kind == UploadedFileKind.XLSX:
            sheets = _parse_xlsx(item.data)
            classification.sheet_names = [
                sheet_name for sheet_name, _columns, _rows in sheets
            ]
            all_rows: list[dict[str, str]] = []
            all_columns: list[str] = []
            for sheet_name, columns, rows in sheets:
                for column in columns:
                    if column not in all_columns:
                        all_columns.append(column)
                for row in rows:
                    enriched = dict(row)
                    enriched["__sheet_name"] = sheet_name
                    all_rows.append(enriched)
            classification.structural_facts = _tabular_facts(
                all_rows,
                file_fact_id=file_fact_id,
                encoding=None,
                observed_format="xlsx",
                declared_columns=all_columns,
            )
            classification.detected_columns = all_columns
            classification.record_count = len(all_rows)
            classification.sequence_kind = SequenceKind.UNKNOWN
            classification.confidence = InputConfidence.HIGH
        else:
            classification.warnings.append("Unsupported or unknown file type.")
            warnings.append(f"{item.source_key}: unsupported file type")
            classification.structural_facts = UploadedFileStructuralFacts(
                file_fact_id=file_fact_id,
                parser_id=_STRUCTURAL_PARSER_ID,
                observed_format=file_kind.value,
                records=[],
                columns=[],
                record_value_lengths=_length_summary([]),
            )
    except Exception as exc:  # Inventory generation must remain total.
        classification.errors.append(str(exc))
        warnings.append(f"{item.source_key}: parse error: {exc}")

    return _ParsedFile(classification=classification, warnings=warnings)


def _fact_prefix(source_key: str) -> str:
    digest = hashlib.sha256(source_key.encode("utf-8")).hexdigest()[:20]
    return f"file_fact_{digest}"


def _kind_from_name(file_name: str) -> UploadedFileKind:
    suffix = Path(file_name).suffix.lower()
    if suffix in FASTA_SUFFIXES:
        return UploadedFileKind.FASTA
    if suffix in CSV_SUFFIXES:
        return UploadedFileKind.CSV
    if suffix in XLSX_SUFFIXES:
        return UploadedFileKind.XLSX
    if suffix in MARKDOWN_SUFFIXES:
        return UploadedFileKind.MARKDOWN
    if suffix in TEXT_SUFFIXES:
        return UploadedFileKind.TEXT
    if suffix == ".pdf":
        return UploadedFileKind.PDF
    if suffix == ".json":
        return UploadedFileKind.JSON
    return UploadedFileKind.UNKNOWN


def _decode_text(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig"), "utf-8-sig"
    for encoding in ("utf-8", "gb18030", "latin-1"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "utf-8-replace"


def _parse_fasta(text: str) -> list[tuple[str, str]]:
    records: list[tuple[str, str]] = []
    header: str | None = None
    sequence_parts: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(">"):
            if header is not None:
                records.append((header, "".join(sequence_parts)))
            header = line[1:].strip() or f"record_{len(records) + 1}"
            sequence_parts = []
        elif header is not None:
            sequence_parts.append(re.sub(r"\s+", "", line))
    if header is not None:
        records.append((header, "".join(sequence_parts)))
    return [(header, sequence) for header, sequence in records if sequence]


def _sequence_kind_from_content(value: str) -> SequenceKind:
    letters = set(_letters(value))
    if not letters:
        return SequenceKind.UNKNOWN
    if letters <= _DNA_IUPAC:
        return SequenceKind.DNA
    if letters <= _RNA_IUPAC and "U" in letters and "T" not in letters:
        return SequenceKind.RNA
    if letters <= (_DNA_IUPAC | {"U"}):
        return SequenceKind.MIXED
    if letters <= _PROTEIN_LETTERS:
        return SequenceKind.PROTEIN
    return SequenceKind.UNKNOWN


def _combined_sequence_kind(sequences: Iterable[str]) -> SequenceKind:
    kinds = {_sequence_kind_from_content(sequence) for sequence in sequences}
    kinds.discard(SequenceKind.UNKNOWN)
    if not kinds:
        return SequenceKind.UNKNOWN
    if len(kinds) == 1:
        return next(iter(kinds))
    return SequenceKind.MIXED


def _letters(value: str) -> str:
    return "".join(character for character in value.upper() if character.isalpha())


def _alphabet_summary(value: str) -> AlphabetContentSummary:
    normalized = _letters(value)
    letters = set(normalized)
    compatible: list[str] = []
    if letters and letters <= _DNA_IUPAC:
        compatible.append("dna_iupac")
    if letters and letters <= _RNA_IUPAC:
        compatible.append("rna_iupac")
    if letters and letters <= _PROTEIN_LETTERS:
        compatible.append("protein_letters")
    whitespace_count = sum(character.isspace() for character in value)
    letter_count = sum(character.isalpha() for character in value)
    return AlphabetContentSummary(
        character_count=len(value),
        letter_count=letter_count,
        whitespace_count=whitespace_count,
        other_character_count=len(value) - whitespace_count - letter_count,
        normalized_letters=normalized,
        alphabet_symbols=sorted(letters),
        compatible_alphabets=compatible,
    )


def _length_summary(lengths: Iterable[int]) -> InputLengthSummary:
    values = [int(value) for value in lengths]
    if not values:
        return InputLengthSummary(count=0, total=0)
    total = sum(values)
    return InputLengthSummary(
        count=len(values),
        total=total,
        minimum=min(values),
        maximum=max(values),
        mean=total / len(values),
    )


def _field_fact(
    *,
    record_fact_id: str,
    position: int,
    column_name: str,
    value: str,
) -> InputFieldFact:
    return InputFieldFact(
        field_fact_id=f"{record_fact_id}.field.{position}",
        column_name=column_name,
        value=value,
        value_length=len(value),
        content=_alphabet_summary(value),
    )


def _fasta_facts(
    records: list[tuple[str, str]],
    *,
    file_fact_id: str,
    encoding: str,
    observed_format: str,
) -> UploadedFileStructuralFacts:
    record_facts: list[InputRecordFact] = []
    for index, (header, sequence) in enumerate(records, start=1):
        record_fact_id = f"{file_fact_id}.record.{index}"
        record_facts.append(
            InputRecordFact(
                record_fact_id=record_fact_id,
                record_index=index,
                label=header,
                fields=[
                    _field_fact(
                        record_fact_id=record_fact_id,
                        position=0,
                        column_name="header",
                        value=header,
                    ),
                    _field_fact(
                        record_fact_id=record_fact_id,
                        position=1,
                        column_name="sequence",
                        value=sequence,
                    ),
                ],
            )
        )
    return UploadedFileStructuralFacts(
        file_fact_id=file_fact_id,
        parser_id=_STRUCTURAL_PARSER_ID,
        observed_format=observed_format,
        encoding=encoding,
        records=record_facts,
        columns=[],
        record_value_lengths=_length_summary(
            len(sequence) for _header, sequence in records
        ),
    )


def _parse_delimited_text(
    text: str,
    file_name: str,
) -> tuple[list[str], list[dict[str, str]]]:
    delimiter = "\t" if Path(file_name).suffix.lower() == ".tsv" else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    columns = [str(name or "").strip() for name in (reader.fieldnames or [])]
    rows: list[dict[str, str]] = []
    for source_row, row in enumerate(reader, start=2):
        normalized = {
            str(key or "").strip(): str(value or "").strip()
            for key, value in row.items()
        }
        normalized["__source_row"] = str(source_row)
        rows.append(normalized)
    return columns, rows


def _public_columns(rows: list[dict[str, str]]) -> list[str]:
    if not rows:
        return []
    return [name for name in rows[0] if not name.startswith("__")]


def _tabular_facts(
    rows: list[dict[str, str]],
    *,
    file_fact_id: str,
    encoding: str | None,
    observed_format: str,
    declared_columns: list[str] | None = None,
) -> UploadedFileStructuralFacts:
    columns = list(declared_columns or _public_columns(rows))
    record_facts: list[InputRecordFact] = []
    for index, row in enumerate(rows, start=1):
        record_fact_id = f"{file_fact_id}.record.{index}"
        source_row_text = str(row.get("__source_row") or "").strip()
        source_row = int(source_row_text) if source_row_text.isdigit() else None
        record_facts.append(
            InputRecordFact(
                record_fact_id=record_fact_id,
                record_index=index,
                source_sheet=str(row.get("__sheet_name") or "").strip() or None,
                source_row=source_row,
                fields=[
                    _field_fact(
                        record_fact_id=record_fact_id,
                        position=position,
                        column_name=column,
                        value=str(row.get(column) or ""),
                    )
                    for position, column in enumerate(columns)
                ],
            )
        )

    column_facts: list[InputColumnFact] = []
    for position, column in enumerate(columns):
        values = [str(row.get(column) or "") for row in rows]
        non_empty = [value for value in values if value != ""]
        contents = [_alphabet_summary(value) for value in non_empty]
        alphabet_counts = {
            alphabet: sum(
                alphabet in content.compatible_alphabets for content in contents
            )
            for alphabet in ("dna_iupac", "rna_iupac", "protein_letters")
        }
        column_facts.append(
            InputColumnFact(
                column_fact_id=f"{file_fact_id}.column.{position}",
                column_name=column,
                position=position,
                non_empty_count=len(non_empty),
                distinct_value_count=len(set(non_empty)),
                value_lengths=_length_summary(len(value) for value in non_empty),
                letter_lengths=_length_summary(
                    len(content.normalized_letters) for content in contents
                ),
                compatible_alphabet_counts=alphabet_counts,
            )
        )

    return UploadedFileStructuralFacts(
        file_fact_id=file_fact_id,
        parser_id=_STRUCTURAL_PARSER_ID,
        observed_format=observed_format,
        encoding=encoding,
        records=record_facts,
        columns=column_facts,
        record_value_lengths=_length_summary(
            sum(field.value_length for field in record.fields)
            for record in record_facts
        ),
    )


def _text_facts(
    text: str,
    *,
    file_fact_id: str,
    encoding: str,
    observed_format: str,
) -> UploadedFileStructuralFacts:
    records: list[InputRecordFact] = []
    if text:
        record_fact_id = f"{file_fact_id}.record.1"
        records.append(
            InputRecordFact(
                record_fact_id=record_fact_id,
                record_index=1,
                fields=[
                    _field_fact(
                        record_fact_id=record_fact_id,
                        position=0,
                        column_name="content",
                        value=text,
                    )
                ],
            )
        )
    return UploadedFileStructuralFacts(
        file_fact_id=file_fact_id,
        parser_id=_STRUCTURAL_PARSER_ID,
        observed_format=observed_format,
        encoding=encoding,
        records=records,
        columns=[],
        record_value_lengths=_length_summary([len(text)] if text else []),
    )


class _JSONNumber(str):
    """Keep the exact numeric token, including precision and exponent."""


def _reject_json_constant(token: str):
    raise ValueError("uploaded_json_invalid")


def _json_facts(data: bytes, file_fact_id: str) -> UploadedFileStructuralFacts:
    """Expose JSON literals under unambiguous object-key and array-index paths."""
    if len(data) > MAX_JSON_INPUT_BYTES:
        raise ValueError("uploaded_json_size_limit")
    encoding = "utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8"
    try:
        document = json.loads(
            data.decode(encoding), object_pairs_hook=unique_json_object,
            parse_int=_JSONNumber, parse_float=_JSONNumber, parse_constant=_reject_json_constant,
        )
    except DuplicateJSONKeyError as exc:
        raise ValueError("uploaded_json_duplicate_key") from exc
    except RecursionError as exc:
        raise ValueError("uploaded_json_depth_limit") from exc
    except ValueError as exc:
        raise ValueError("uploaded_json_invalid") from exc

    record_id = f"{file_fact_id}.record.1"
    fields: list[InputFieldFact] = []

    def visit(value, path: str, depth: int) -> None:
        if depth > 32:
            raise ValueError("uploaded_json_depth_limit")
        # Path metadata must fit a facts page even after JSON escaping.
        if len(path) > 512:
            raise ValueError("uploaded_json_path_limit")
        if isinstance(value, dict) and value:
            for key, child in value.items():
                visit(child, f"{path}[{json.dumps(key)}]", depth + 1)
        elif isinstance(value, list) and value:
            for index, child in enumerate(value):
                visit(child, f"{path}[{index}]", depth + 1)
        else:
            if len(fields) >= 1024:
                raise ValueError("uploaded_json_field_count_limit")
            literal = str(value) if isinstance(value, _JSONNumber) else json.dumps(value)
            fields.append(_field_fact(
                record_fact_id=record_id, position=len(fields), column_name=path, value=literal,
            ))

    visit(document, "$", 0)
    return UploadedFileStructuralFacts(
        file_fact_id=file_fact_id, parser_id=_STRUCTURAL_PARSER_ID,
        observed_format="json", encoding=encoding,
        records=[InputRecordFact(record_fact_id=record_id, record_index=1, fields=fields)],
        record_value_lengths=_length_summary([sum(field.value_length for field in fields)]),
    )


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _cell_value(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = cell.attrib.get("t")
    if cell_type == "inlineStr":
        texts = [
            text_node.text or ""
            for text_node in cell.iter()
            if _strip_ns(text_node.tag) == "t"
        ]
        return "".join(texts)

    value_node = next(
        (child for child in cell if _strip_ns(child.tag) == "v"),
        None,
    )
    if value_node is None or value_node.text is None:
        return ""
    value = value_node.text
    if cell_type == "s":
        try:
            return shared_strings[int(value)]
        except (ValueError, IndexError):
            return ""
    return value


def _column_index(cell_ref: str) -> int:
    letters = "".join(
        character for character in cell_ref if character.isalpha()
    ).upper()
    index = 0
    for character in letters:
        index = index * 26 + (ord(character) - ord("A") + 1)
    return max(index - 1, 0)


def _parse_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    try:
        raw = zf.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ET.fromstring(raw)
    values: list[str] = []
    for item in root:
        if _strip_ns(item.tag) != "si":
            continue
        values.append(
            "".join(
                node.text or ""
                for node in item.iter()
                if _strip_ns(node.tag) == "t"
            )
        )
    return values


def _parse_sheet_names(zf: zipfile.ZipFile) -> list[str]:
    try:
        root = ET.fromstring(zf.read("xl/workbook.xml"))
    except KeyError:
        return []
    names: list[str] = []
    for node in root.iter():
        if _strip_ns(node.tag) == "sheet":
            names.append(node.attrib.get("name") or f"sheet{len(names) + 1}")
    return names


def _parse_xlsx(
    data: bytes,
) -> list[tuple[str, list[str], list[dict[str, str]]]]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        shared_strings = _parse_shared_strings(zf)
        sheet_names = _parse_sheet_names(zf)
        sheet_paths = sorted(
            name
            for name in zf.namelist()
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        )
        parsed: list[tuple[str, list[str], list[dict[str, str]]]] = []
        for index, sheet_path in enumerate(sheet_paths):
            sheet_name = (
                sheet_names[index]
                if index < len(sheet_names)
                else Path(sheet_path).stem
            )
            columns, rows = _parse_xlsx_sheet(zf.read(sheet_path), shared_strings)
            if columns or rows:
                parsed.append((sheet_name, columns, rows))
        return parsed


def _parse_xlsx_sheet(
    raw_xml: bytes,
    shared_strings: list[str],
) -> tuple[list[str], list[dict[str, str]]]:
    root = ET.fromstring(raw_xml)
    raw_rows: list[tuple[int, list[str]]] = []
    for row in root.iter():
        if _strip_ns(row.tag) != "row":
            continue
        row_number_text = str(row.attrib.get("r") or "").strip()
        row_number = (
            int(row_number_text) if row_number_text.isdigit() else len(raw_rows) + 1
        )
        values: list[str] = []
        for cell in row:
            if _strip_ns(cell.tag) != "c":
                continue
            index = _column_index(cell.attrib.get("r", "A1"))
            while len(values) <= index:
                values.append("")
            values[index] = _cell_value(cell, shared_strings).strip()
        if any(values):
            raw_rows.append((row_number, values))

    if not raw_rows:
        return [], []
    headers = [
        header.strip() or f"column_{index + 1}"
        for index, header in enumerate(raw_rows[0][1])
    ]
    rows: list[dict[str, str]] = []
    for source_row, raw_row in raw_rows[1:]:
        row = {
            headers[index]: (
                raw_row[index].strip() if index < len(raw_row) else ""
            )
            for index in range(len(headers))
        }
        if any(row.values()):
            row["__source_row"] = str(source_row)
            rows.append(row)
    return headers, rows
