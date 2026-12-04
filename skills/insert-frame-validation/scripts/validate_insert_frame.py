#!/usr/bin/env python3
"""Validate coding insert frame, ORF properties, and fusion-tag assumptions."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from typing import Any


STOP_CODONS = {"TAA", "TAG", "TGA"}
SCHEMA_VERSION = "insert_frame_validation.v2"

VECTOR_POLICIES = {
    "pet-28a": {
        "display_name": "pET-28a(+)",
        "notes": [
            "The vector name does not determine the selected tag configuration; use explicit CLI evidence.",
        ],
    },
    "puc19": {
        "display_name": "pUC19",
        "notes": ["pUC19 is usually a cloning vector; expression-frame checks depend on the inserted cassette."],
    },
}

VECTOR_ALIASES = {
    "pet28a": "pet-28a",
    "pet-28a": "pet-28a",
    "pet-28a+": "pet-28a",
    "puc19": "puc19",
}


def _normalize_vector_key(value: str) -> str:
    raw = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    compact = raw.replace("-", "")
    return VECTOR_ALIASES.get(raw) or VECTOR_ALIASES.get(compact) or raw


def _normalize_dna(value: str, *, label: str) -> str:
    sequence = re.sub(r"\s+", "", str(value or "")).upper()
    invalid = sorted(set(sequence) - set("ATCGN"))
    if invalid:
        raise ValueError(f"{label} contains invalid DNA characters: {''.join(invalid)}")
    return sequence


def _file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _sequence_sha256(sequence: str) -> str:
    return "sha256:" + hashlib.sha256(sequence.encode("ascii")).hexdigest()


def _payload_sha256(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _read_sequence(value: str) -> tuple[str, str, str, str]:
    if os.path.isfile(value):
        header = ""
        records: list[tuple[str, list[str]]] = []
        seq: list[str] = []
        with open(value, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                if line.startswith(">"):
                    if header or seq:
                        records.append((header, seq))
                    header = line[1:].split()[0]
                    if not header:
                        raise ValueError("insert FASTA contains an empty header")
                    seq = []
                else:
                    seq.append(line)
        if header or seq:
            records.append((header, seq))
        if len(records) != 1:
            raise ValueError(
                f"insert FASTA must contain exactly one record; found {len(records)}"
            )
        record_header, record_chunks = records[0]
        return (
            record_header or os.path.splitext(os.path.basename(value))[0],
            _normalize_dna("".join(record_chunks), label="insert sequence"),
            os.path.abspath(value),
            _file_sha256(value),
        )
    return "insert", _normalize_dna(value, label="insert sequence"), "", ""


def _bool_from_args(
    explicit_true: bool, explicit_false: bool
) -> bool | None:
    if explicit_true:
        return True
    if explicit_false:
        return False
    return None


def _build_vector_context(args: argparse.Namespace) -> dict[str, Any]:
    key = _normalize_vector_key(args.vector)
    policy = VECTOR_POLICIES.get(key, {})
    n_tag = _bool_from_args(
        args.n_terminal_tag,
        args.no_n_terminal_tag,
    )
    c_tag = _bool_from_args(
        args.c_terminal_tag,
        args.no_c_terminal_tag,
    )
    missing_inputs: list[str] = []
    if n_tag is None:
        missing_inputs.append("n_terminal_tag/no_n_terminal_tag")
    if c_tag is None:
        missing_inputs.append("c_terminal_tag/no_c_terminal_tag")
    if (n_tag is True or c_tag is True) and args.bases_before_insert is None:
        missing_inputs.append("bases_before_insert")
    return {
        "name": args.vector,
        "key": key,
        "display_name": policy.get("display_name", args.vector),
        "n_terminal_tag": n_tag,
        "c_terminal_tag": c_tag,
        "bases_before_insert": args.bases_before_insert,
        "notes": policy.get("notes", []),
        "assumption_source": "explicit_cli",
        "missing_inputs": missing_inputs,
    }


def _junction_proposal_context(
    path: str,
) -> tuple[dict[str, Any], dict[str, Any], bool, bool]:
    if not path or not os.path.isfile(path):
        raise ValueError("junction_proposal_path_missing")
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != "vector_junction_proposal.v1"
        or payload.get("status") != "success"
    ):
        raise ValueError("junction_proposal_not_ready")
    frame = payload.get("frame_assumptions")
    vector = payload.get("resolved_vector")
    if not isinstance(frame, dict) or not isinstance(vector, dict):
        raise ValueError("junction_proposal_frame_binding_missing")
    offset = frame.get("bases_before_insert")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError("junction_proposal_bases_before_insert_invalid")
    context = {
        "name": str(vector.get("name") or ""),
        "key": _normalize_vector_key(str(vector.get("name") or "")),
        "display_name": str(vector.get("name") or ""),
        "n_terminal_tag": bool(frame.get("n_terminal_tag")),
        "c_terminal_tag": bool(frame.get("c_terminal_tag")),
        "bases_before_insert": offset,
        "notes": [str(frame.get("rationale") or "")],
        "assumption_source": "verified_vector_junction_proposal",
        "missing_inputs": [],
    }
    binding = {
        "path": os.path.abspath(path),
        "sha256": _file_sha256(path),
        "profile_id": str(payload.get("profile_id") or ""),
        "resolved_vector": vector,
    }
    return (
        context,
        binding,
        bool(frame.get("expect_insert_start")),
        bool(frame.get("expect_insert_stop")),
    )


def _codons_excluding_terminal(seq: str) -> list[str]:
    end = len(seq) - 3 if len(seq) >= 3 and seq[-3:] in STOP_CODONS else len(seq)
    return [seq[i : i + 3] for i in range(0, max(end, 0), 3) if len(seq[i : i + 3]) == 3]


def validate(
    seq: str,
    *,
    expect_start: bool,
    expect_stop: bool,
    allow_internal_stop: bool,
    vector_context: dict[str, Any] | None = None,
    auto_fix: bool = False,
) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    recommendations: list[str] = []
    fixed = seq
    fix_changes: list[str] = []
    vector_context = vector_context or {}
    n_terminal_tag = bool(vector_context.get("n_terminal_tag"))
    c_terminal_tag = bool(vector_context.get("c_terminal_tag"))

    if not seq:
        errors.append("empty sequence")
    invalid = sorted(set(seq) - set("ATCGN"))
    if invalid:
        errors.append(f"invalid DNA characters: {''.join(invalid)}")
    if len(seq) % 3 != 0:
        errors.append("length is not a multiple of 3")

    starts_with_atg = seq.startswith("ATG")
    terminal = seq[-3:] if len(seq) >= 3 else ""
    has_terminal_stop = terminal in STOP_CODONS

    if expect_start and not starts_with_atg:
        errors.append("missing ATG start codon")
        recommendations.append("add ATG to the 5' end or select a vector-provided start codon")
        if auto_fix:
            fixed = "ATG" + fixed
            fix_changes.append("added 5' ATG start codon")
    elif n_terminal_tag:
        # A fusion may intentionally retain the insert's initiator methionine.
        # ``expect_start`` is explicit, proposal-bound evidence for that choice;
        # do not turn it into a contradictory warning merely because an
        # upstream tag is also retained.
        if starts_with_atg and not expect_start:
            warnings.append(
                "insert starts with ATG while the vector is configured with an N-terminal fusion tag"
            )
            recommendations.append("confirm whether to remove the insert ATG and use the vector start codon")
            if auto_fix and fixed.startswith("ATG"):
                fixed = fixed[3:]
                fix_changes.append("removed 5' ATG for N-terminal fusion-tag design")
    if expect_stop and not has_terminal_stop:
        errors.append("missing terminal stop codon")
        recommendations.append("add a terminal stop codon, commonly TAA, unless the vector supplies one")
        if auto_fix:
            fixed = fixed + "TAA"
            fix_changes.append("added 3' TAA stop codon")
    elif c_terminal_tag:
        if has_terminal_stop and not expect_stop:
            warnings.append(
                "terminal stop codon is present while the vector is configured with a C-terminal fusion tag"
            )
            recommendations.append("confirm whether to remove the stop codon for C-terminal tag read-through")
            if auto_fix and fixed[-3:] in STOP_CODONS:
                removed = fixed[-3:]
                fixed = fixed[:-3]
                fix_changes.append(f"removed 3' stop codon {removed} for C-terminal fusion-tag design")
    elif not expect_stop and has_terminal_stop:
        warnings.append("terminal stop codon present although fusion/no-stop design may be expected")

    codons = _codons_excluding_terminal(seq)
    internal_stops = [idx + 1 for idx, codon in enumerate(codons) if codon in STOP_CODONS]
    if internal_stops and not allow_internal_stop:
        errors.append(f"internal stop codons at codon positions {internal_stops[:10]}")

    bases_before_insert = vector_context.get("bases_before_insert")
    frame_offset = None
    if bases_before_insert is not None:
        frame_offset = int(bases_before_insert) % 3
        if frame_offset != 0:
            errors.append(
                f"fusion frame is offset by {frame_offset} bp before the insert"
            )
            recommendations.append(
                "shift the insertion boundary or add a validated linker length that restores a multiple-of-3 frame"
            )

    status = "fail" if errors else ("warn" if warnings else "pass")
    return {
        "status": status,
        "schema_version": SCHEMA_VERSION,
        "errors": errors,
        "warnings": warnings,
        "recommendations": recommendations,
        "metrics": {
            "length_bp": len(seq),
            "codon_count": len(seq) // 3,
            "start_codon": seq[:3] if len(seq) >= 3 else "",
            "terminal_codon": terminal,
            "internal_stop_count": len(internal_stops),
            "fusion_frame_offset_bp": frame_offset,
        },
        "vector_context": vector_context,
        "auto_fix": {
            "requested": auto_fix,
            "changes": fix_changes,
            "fixed_sequence": fixed if fix_changes else "",
            "fixed_length_bp": len(fixed) if fix_changes else 0,
            "requires_expert_review": bool(fix_changes or errors or warnings),
        },
        "requires_expert_review": bool(errors or warnings),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", default="")
    parser.add_argument("--expect-start", action="store_true")
    parser.add_argument("--expect-stop", action="store_true")
    parser.add_argument("--allow-internal-stop", action="store_true")
    parser.add_argument("--vector", default="")
    parser.add_argument(
        "--junction-proposal",
        default="",
        help=(
            "Verified vector_junction_proposal.v1 supplying the exact vector, "
            "tag, frame-boundary, and start/stop assumptions."
        ),
    )
    parser.add_argument("--bases-before-insert", type=int, default=None)
    parser.add_argument("--n-terminal-tag", action="store_true")
    parser.add_argument("--no-n-terminal-tag", action="store_true")
    parser.add_argument("--c-terminal-tag", action="store_true")
    parser.add_argument("--no-c-terminal-tag", action="store_true")
    parser.add_argument("--auto-fix", action="store_true")
    args = parser.parse_args()
    try:
        if args.n_terminal_tag and args.no_n_terminal_tag:
            raise ValueError(
                "--n-terminal-tag and --no-n-terminal-tag are mutually exclusive"
            )
        if args.c_terminal_tag and args.no_c_terminal_tag:
            raise ValueError(
                "--c-terminal-tag and --no-c-terminal-tag are mutually exclusive"
            )
        if args.junction_proposal and (
            args.vector
            or args.bases_before_insert is not None
            or args.n_terminal_tag
            or args.no_n_terminal_tag
            or args.c_terminal_tag
            or args.no_c_terminal_tag
        ):
            raise ValueError(
                "--junction-proposal cannot be combined with manual vector/frame arguments"
            )

        name, seq, source_path, source_file_sha256 = _read_sequence(args.input)
        proposal_binding: dict[str, Any] | None = None
        proposal_expect_start = False
        proposal_expect_stop = False
        if args.junction_proposal:
            (
                vector_context,
                proposal_binding,
                proposal_expect_start,
                proposal_expect_stop,
            ) = _junction_proposal_context(args.junction_proposal)
        elif args.vector:
            vector_context = _build_vector_context(args)
        else:
            vector_context = {
                "name": "",
                "key": "",
                "display_name": "",
                "n_terminal_tag": args.n_terminal_tag,
                "c_terminal_tag": args.c_terminal_tag,
                "bases_before_insert": args.bases_before_insert,
                "notes": [],
                "assumption_source": "explicit_cli",
                "missing_inputs": (
                    ["bases_before_insert"]
                    if (args.n_terminal_tag or args.c_terminal_tag)
                    and args.bases_before_insert is None
                    else []
                ),
            }
        missing_inputs = list(vector_context.get("missing_inputs") or [])
        validation = validate(
            seq,
            expect_start=args.expect_start or proposal_expect_start,
            expect_stop=args.expect_stop or proposal_expect_stop,
            allow_internal_stop=args.allow_internal_stop,
            vector_context=vector_context,
            # Never rewrite an insert while the fusion context is incomplete.
            auto_fix=args.auto_fix and not missing_inputs,
        )
        if missing_inputs:
            validation["status"] = "requires_input"
            validation["missing_inputs"] = missing_inputs
            validation["reason"] = (
                "fusion-frame validation requires explicit tag and frame-boundary "
                "evidence; vector names are not evidence for a tag configuration"
            )
            validation["requires_expert_review"] = True
            validation["auto_fix"]["requested"] = args.auto_fix
            validation["auto_fix"]["blocked_by_missing_context"] = True
        payload = {
            "schema_version": SCHEMA_VERSION,
            "sequence_id": name,
            "source_sequence": {
                "path": source_path,
                "source_file_sha256": source_file_sha256,
                "sequence_sha256": _sequence_sha256(seq),
                "length_bp": len(seq),
            },
            "junction_proposal": proposal_binding,
            **validation,
        }
        if args.output:
            with open(args.output, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            artifact = {
                "role": "insert_frame_validation",
                "path": os.path.abspath(args.output),
                "sha256": _file_sha256(args.output),
                "schema_version": SCHEMA_VERSION,
                "payload_sha256": _payload_sha256(payload),
            }
            payload["artifact"] = artifact
            payload["output_artifacts"] = [artifact]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        sys.exit(1)


if __name__ == "__main__":
    main()
