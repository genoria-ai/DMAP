#!/usr/bin/env python3
"""Validate oligo order file (CSV) for completeness and correctness.

Usage:
    python validate_order.py --input /path/to/oligo_order.csv
    python validate_order.py --input /path/to/order_summary.json  # also accepts JSON
"""

import argparse
import csv
import hashlib
import json
import os
import re
import sys
from pathlib import Path


_REVIEW_CONTRACT_PATH = Path(__file__).resolve().parent.parent / "contracts" / "review_interactions.v1.json"
_REVIEW_CONTRACT_RELATIVE_PATH = "skills/oligo-order/contracts/review_interactions.v1.json"
_REVIEW_CONTRACT_ID = "oligo-order.review-interactions.v1"


def _review_interaction():
    content = _REVIEW_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    interaction = (payload.get("interactions") or {}).get("order_package_complete")
    if (
        payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _REVIEW_CONTRACT_ID
        or payload.get("owner_skill") != "oligo-order"
        or not isinstance(interaction, dict)
        or interaction.get("kind") != "review"
        or interaction.get("review_type") != "order_preview"
    ):
        raise ValueError("order_review_contract_invalid")
    binding = {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _REVIEW_CONTRACT_ID,
        "interaction_id": "order_package_complete",
        "owner_skill": "oligo-order",
        "path": _REVIEW_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }
    return interaction, binding


def make_check(name, passed, severity, message, value=None, threshold=None):
    c = {"name": name, "pass": passed, "severity": severity, "message": message}
    if value is not None:
        c["value"] = value
    if threshold is not None:
        c["threshold"] = threshold
    return c


def _normalize_sequence(value):
    return re.sub(r"\s+", "", str(value or "")).upper()


def _normalize_checksum(value):
    digest = str(value or "").strip().lower()
    return digest.split(":", 1)[1] if digest.startswith("sha256:") else digest


def _order_sequence_list_checksum(oligos):
    canonical = "".join(
        "\t".join(
            [
                str(index),
                str(oligo.get("name") or ""),
                _normalize_sequence(oligo.get("sequence") or ""),
            ]
        )
        + "\n"
        for index, oligo in enumerate(oligos, start=1)
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def read_oligos(filepath):
    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".json":
        with open(filepath) as f:
            data = json.load(f)
        csv_path = data.get("output_file", "")
        if csv_path and os.path.isfile(csv_path):
            return read_csv(csv_path), csv_path
        oligos = data.get("oligos") or data.get("primers") or []
        if isinstance(data, list):
            oligos = data
        return oligos, filepath
    return read_csv(filepath), filepath


def read_csv(filepath):
    oligos = []
    with open(filepath, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            oligos.append({
                "name": row.get("Name", row.get("name", "")),
                "sequence": row.get("Sequence", row.get("sequence", "")),
                "length": row.get("Length", row.get("length", "")),
                "tm": row.get("Tm", row.get("tm", "")),
                "gc": row.get("GC%", row.get("gc", row.get("GC", ""))),
            })
    return oligos


def validate(oligos, csv_path):
    checks = []

    # 1. valid_bases_only
    invalid = [(o["name"], o["sequence"]) for o in oligos
               if o.get("sequence") and not re.match(r"^[ATGC]+$", o["sequence"].upper())]
    checks.append(make_check(
        "valid_bases_only", len(invalid) == 0, "error",
        f"All sequences contain only ATGC" if not invalid else f"{len(invalid)} oligos have invalid bases: {[n for n,_ in invalid[:3]]}",
        value=len(invalid), threshold="0 invalid"))

    # 2. no_duplicate_sequences
    seqs = [o["sequence"].upper() for o in oligos if o.get("sequence")]
    dup_count = len(seqs) - len(set(seqs))
    checks.append(make_check(
        "no_duplicate_sequences", dup_count == 0, "error",
        f"All sequences unique" if dup_count == 0 else f"{dup_count} duplicate sequences found",
        value=dup_count, threshold="0 duplicates"))

    # 3. name_format (≤32 chars, alphanumeric + underscore + hyphen, unique)
    bad_names = [o["name"] for o in oligos
                 if not o.get("name") or not re.match(r"^[A-Za-z0-9_\-]+$", o["name"]) or len(o["name"]) > 32]
    name_list = [o.get("name", "") for o in oligos]
    dup_names = len(name_list) - len(set(name_list))
    all_name_issues = len(bad_names) + (1 if dup_names > 0 else 0)
    msg = "All names valid" if all_name_issues == 0 else ""
    if bad_names:
        msg += f"{len(bad_names)} names invalid format: {bad_names[:3]}. "
    if dup_names > 0:
        msg += f"{dup_names} duplicate names."
    checks.append(make_check(
        "name_format", all_name_issues == 0, "warning",
        msg.strip(),
        value=all_name_issues, threshold="≤32 chars, [A-Za-z0-9_-], unique"))

    # 4. count_range
    count = len(oligos)
    in_range = 1 <= count <= 192
    checks.append(make_check(
        "count_range", in_range, "error",
        f"{count} oligos (within 1-192)" if in_range else f"{count} oligos (outside 1-192 range)",
        value=count, threshold="1-192"))

    # 5. csv_columns_complete
    if csv_path and os.path.isfile(csv_path):
        with open(csv_path, newline="") as f:
            reader = csv.reader(f)
            headers = [h.strip().lower() for h in next(reader, [])]
        required = {"name", "sequence", "length", "tm", "gc%", "scale", "purification"}
        found = {h for h in headers if h in required}
        missing = required - found
        checks.append(make_check(
            "csv_columns_complete", len(missing) == 0, "error",
            f"All 7 required columns present" if not missing else f"Missing columns: {missing}",
            value=list(found), threshold="name, sequence, length, tm, gc%, scale, purification"))
    else:
        checks.append(make_check(
            "csv_columns_complete", True, "warning",
            "Input is JSON, CSV column check skipped"))

    # 6. cost_estimate (warning): tiered pricing
    cost = 0.0
    for o in oligos:
        seq_len = len(o.get("sequence", ""))
        if seq_len <= 60:
            cost += seq_len * 0.3
        elif seq_len <= 120:
            cost += seq_len * 1.5
        else:
            cost += seq_len * 2.0
    cost = round(cost, 2)
    total_bases = sum(len(o.get("sequence", "")) for o in oligos)
    checks.append(make_check(
        "cost_estimate", cost <= 1000, "warning",
        f"Estimated cost: Y{cost} ({total_bases} bases, tiered pricing)" +
        (" — exceeds Y1000, consider splitting" if cost > 1000 else ""),
        value=cost, threshold="<=Y1000 recommended"))

    return checks


def main():
    parser = argparse.ArgumentParser(description="Validate oligo order file")
    parser.add_argument("--input", required=True, help="Order CSV or JSON file (absolute path)")
    parser.add_argument(
        "--order-sequence-list-sha256",
        default="",
        help="expected semantic hash of ordered Name/Sequence rows",
    )
    args = parser.parse_args()

    if not os.path.isfile(args.input):
        print(json.dumps({"status": "error", "error": f"File not found: {args.input}"}))
        sys.exit(1)

    try:
        oligos, csv_path = read_oligos(args.input)
    except Exception as e:
        print(json.dumps({"status": "error", "error": f"Failed to read input: {e}"}))
        sys.exit(1)

    if not oligos:
        print(json.dumps({"status": "fail", "summary": "No oligos found in input",
                          "checks": [], "pass_count": 0, "fail_count": 1, "warn_count": 0}))
        sys.exit(1)

    checks = validate(oligos, csv_path)
    observed_sequence_list_hash = _order_sequence_list_checksum(oligos)
    if args.order_sequence_list_sha256:
        sequence_list_matches = (
            _normalize_checksum(args.order_sequence_list_sha256)
            == _normalize_checksum(observed_sequence_list_hash)
        )
        checks.append(make_check(
            "order_sequence_list_identity",
            sequence_list_matches,
            "error",
            (
                "Ordered Name/Sequence rows match the declared semantic hash"
                if sequence_list_matches
                else "Ordered Name/Sequence rows conflict with the declared semantic hash"
            ),
            value=observed_sequence_list_hash,
            threshold=args.order_sequence_list_sha256,
        ))

    fail_count = sum(1 for c in checks if not c["pass"] and c["severity"] == "error")
    warn_count = sum(1 for c in checks if not c["pass"] and c["severity"] == "warning")
    pass_count = sum(1 for c in checks if c["pass"])

    status = "fail" if fail_count > 0 else "warn" if warn_count > 0 else "pass"
    result = {
        "status": status,
        "summary": f"{pass_count}/{len(checks)} checks passed" +
                   (f", {fail_count} failed, {warn_count} warnings" if fail_count or warn_count else ""),
        "checks": checks,
        "pass_count": pass_count,
        "fail_count": fail_count,
        "warn_count": warn_count,
        "order_sequence_list_sha256": observed_sequence_list_hash,
        "error": None,
    }
    if fail_count == 0:
        interaction, binding = _review_interaction()
        result["next_review"] = {
            "tool": "request_expert_review",
            "review_type": interaction["review_type"],
            "summary": interaction["summary"],
            "reasoning": interaction["reasoning"],
            "data": {
                "decision": "requires_review",
                "validation": {key: value for key, value in result.items() if key != "next_review"},
                "order_file": os.path.abspath(args.input),
                "review_contract_required": True,
                "review_contract_id": binding["contract_id"],
                "review_contract": binding,
                "interaction_contract": binding,
            },
            "options": interaction["actions"],
            "review_contract_required": True,
            "review_contract_id": binding["contract_id"],
            "review_contract": binding,
        }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
