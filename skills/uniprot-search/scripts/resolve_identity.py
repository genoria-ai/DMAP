#!/usr/bin/env python3
"""Resolve UniProt search results into a traceable sequence identity bundle."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any


# Deterministic relevance filter (mirrors resolve_multisource_identity):
# exclude "-like" family look-alikes, Fragment/partial records, and entries far
# shorter than the family's full-length reference. After _normalize, a hyphenated
# "-like" annotation becomes a standalone "like" token.
_LIKE_RE = re.compile(r"\blike\b")
_SHORT_LENGTH_RATIO = 0.6


def _entry_name_blob(entry: dict[str, Any]) -> str:
    fields = [
        entry.get("protein_name", ""),
        entry.get("entry_name", ""),
        entry.get("function", ""),
    ]
    return _normalize(" ".join(str(item) for item in fields if item))


def _name_disqualify_reason(entry: dict[str, Any]) -> str:
    name = _entry_name_blob(entry)
    if _LIKE_RE.search(name):
        return "family_lookalike_like_name"
    if "fragment" in name:
        return "fragment_record"
    if "partial" in name:
        return "partial_cds"
    return ""


def _apply_relevance_filter(results: list[dict[str, Any]]) -> None:
    """Tag each UniProt entry with `eligible` / `disqualification_reason` in
    place. Length reference is the max length among name-clean entries."""
    reference_length = 0
    for entry in results:
        reason = _name_disqualify_reason(entry)
        entry["disqualification_reason"] = reason
        if not reason:
            reference_length = max(reference_length, int(entry.get("length") or 0))
    for entry in results:
        if entry.get("disqualification_reason"):
            entry["eligible"] = False
            continue
        length = int(entry.get("length") or 0)
        if reference_length and length and length < _SHORT_LENGTH_RATIO * reference_length:
            entry["disqualification_reason"] = (
                f"too_short_vs_family_reference:{length}<{int(_SHORT_LENGTH_RATIO * reference_length)}"
            )
            entry["eligible"] = False
        else:
            entry["eligible"] = True


def _normalize(text: str) -> str:
    return " ".join(text.lower().replace("_", " ").replace("-", " ").split())


def _candidate_text(entry: dict[str, Any]) -> str:
    fields = [
        entry.get("accession", ""),
        entry.get("entry_name", ""),
        entry.get("protein_name", ""),
        entry.get("organism", ""),
        " ".join(entry.get("gene_names") or []),
        entry.get("function", ""),
    ]
    return _normalize(" ".join(str(item) for item in fields if item))


def _score_candidate(
    entry: dict[str, Any],
    *,
    requested_target: str,
    requested_variant: str,
    preferred_accession: str,
) -> int:
    score = 0
    text = _candidate_text(entry)
    accession = str(entry.get("accession") or "").upper()
    target = _normalize(requested_target)
    variant = _normalize(requested_variant)

    if preferred_accession and accession == preferred_accession.upper():
        score += 120
    if target and target in text:
        score += 35
    if variant and variant in text:
        score += 35
    if entry.get("sequence"):
        score += 20
    if entry.get("reviewed") is True:
        score += 10
    return score


def _write_text(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)


def _write_json(path: str, payload: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)


def _brief_candidates(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "accession": item.get("accession"),
            "entry_name": item.get("entry_name"),
            "protein_name": item.get("protein_name"),
            "organism": item.get("organism"),
            "gene_names": item.get("gene_names") or [],
            "length": item.get("length"),
            "eligible": item.get("eligible", True),
            "disqualification_reason": item.get("disqualification_reason") or None,
        }
        for item in results[:10]
    ]


def _has_direct_target_match(entry: dict[str, Any], requested_target: str, requested_variant: str) -> bool:
    terms = {
        _normalize(requested_target or ""),
        _normalize(requested_variant or ""),
    }
    terms.discard("")
    if not terms:
        return False
    text = _candidate_text(entry)
    accession = str(entry.get("accession") or "").upper()
    entry_name = _normalize(str(entry.get("entry_name") or ""))
    genes = {_normalize(str(item)) for item in entry.get("gene_names") or []}
    for term in terms:
        if accession == term.upper():
            return True
        if entry_name == term:
            return True
        if term in genes:
            return True
        if term in text:
            return True
    return False


def _requires_candidate_choice(
    *,
    selected: dict[str, Any],
    requested_target: str,
    requested_variant: str,
) -> bool:
    return not _has_direct_target_match(selected, requested_target, requested_variant)


def _write_review_payload(
    path: str,
    *,
    requested_target: str,
    requested_variant: str,
    ranked: list[dict[str, Any]],
    error: str,
    selected: dict[str, Any] | None = None,
) -> dict[str, Any]:
    review_payload = {
        "decision": "requires_review",
        "requested_target": requested_target,
        "requested_variant": requested_variant or requested_target,
        "error": error,
        "selected_candidate": _brief_candidates([selected])[0] if selected else None,
        "candidates": _brief_candidates(ranked),
    }
    _write_json(path, review_payload)
    return review_payload


def resolve_identity(
    *,
    input_path: str,
    requested_target: str,
    requested_variant: str,
    gene_slug: str,
    output_fasta: str,
    output_identity: str,
    output_review_payload: str,
    preferred_accession: str = "",
) -> dict[str, Any]:
    with open(input_path, encoding="utf-8") as handle:
        data = json.load(handle)

    if data.get("status") == "error":
        return {
            "status": "error",
            "error": data.get("error") or "UniProt search failed",
            "input": input_path,
            "fallback_allowed": False,
        }

    results = data.get("results") or []
    if not results:
        return {
            "status": "requires_review",
            "error": "No UniProt results available to resolve identity",
            "input": input_path,
            "candidates": [],
            "fallback_allowed": False,
        }

    variant = requested_variant or requested_target
    # Enforce the relevance filter before ranking: "-like" look-alikes,
    # fragments, partials, and truncated hits are excluded from selection
    # (they remain visible in the candidate list, flagged, for review).
    _apply_relevance_filter(results)
    eligible = [item for item in results if item.get("eligible")]
    display_ranked = sorted(
        results,
        key=lambda item: (
            1 if item.get("eligible") else 0,
            _score_candidate(
                item,
                requested_target=requested_target,
                requested_variant=variant,
                preferred_accession=preferred_accession,
            ),
        ),
        reverse=True,
    )
    if not eligible:
        review_payload = _write_review_payload(
            output_review_payload,
            requested_target=requested_target,
            requested_variant=variant,
            ranked=display_ranked,
            selected=None,
            error=(
                "All UniProt candidates were excluded by the relevance filter "
                "(-like / fragment / partial / too short); no full-length target remains."
            ),
        )
        return {
            "status": "requires_review",
            "summary": "Sequence identity requires expert review: no full-length candidate survived filtering",
            "review_payload": output_review_payload,
            "selected_candidate": review_payload["selected_candidate"],
            "candidates": review_payload["candidates"],
            "fallback_allowed": False,
        }
    ranked = sorted(
        eligible,
        key=lambda item: _score_candidate(
            item,
            requested_target=requested_target,
            requested_variant=variant,
            preferred_accession=preferred_accession,
        ),
        reverse=True,
    )
    selected = ranked[0]
    selected_score = _score_candidate(
        selected,
        requested_target=requested_target,
        requested_variant=variant,
        preferred_accession=preferred_accession,
    )
    sequence = str(selected.get("sequence") or "").strip().upper()
    if _requires_candidate_choice(
        selected=selected,
        requested_target=requested_target,
        requested_variant=variant,
    ):
        review_payload = _write_review_payload(
            output_review_payload,
            requested_target=requested_target,
            requested_variant=variant,
            ranked=ranked,
            selected=selected,
            error=(
                "Requested target is ambiguous or does not directly match the best "
                "UniProt candidate. User/expert selection is required before "
                "downstream design."
            ),
        )
        return {
            "status": "requires_review",
            "summary": "Sequence identity requires candidate selection before downstream design",
            "review_payload": output_review_payload,
            "selected_candidate": review_payload["selected_candidate"],
            "candidates": review_payload["candidates"],
            "fallback_allowed": False,
        }
    if not sequence:
        return {
            "status": "requires_review",
            "error": "Best UniProt candidate has no protein sequence",
            "selected_candidate": _brief_candidates([selected])[0],
            "candidates": _brief_candidates(ranked),
            "fallback_allowed": False,
        }

    identity_warnings: list[str] = []
    resolved_sequence_type = "raw_database_hit"
    identity_confidence = "medium"

    if selected_score < 30 or resolved_sequence_type == "unresolved":
        review_payload = {
            "decision": "requires_review",
            "requested_target": requested_target,
            "requested_variant": variant,
            "resolved_sequence_type": resolved_sequence_type,
            "identity_confidence": identity_confidence,
            "identity_warnings": identity_warnings,
            "selected_candidate": _brief_candidates([selected])[0],
            "candidates": _brief_candidates(ranked),
        }
        _write_json(output_review_payload, review_payload)
        return {
            "status": "requires_review",
            "summary": "Sequence identity requires expert review before downstream design",
            "review_payload": output_review_payload,
            "fallback_allowed": False,
        }

    # Compatibility-only resolver: do not emit an identity/FASTA that could be
    # mistaken for the canonical approval chain.  The multi-source resolver is
    # also the sole canonical path for UniProt-only inputs and emits strict,
    # hash-bound SequenceIdentityV3 review data.
    review_payload = {
        "decision": "requires_review",
        "requested_target": requested_target,
        "requested_variant": variant,
        "resolved_sequence_type": resolved_sequence_type,
        "selected_candidate": _brief_candidates([selected])[0],
        "candidates": _brief_candidates(ranked),
        "identity_confidence": identity_confidence,
        "identity_warnings": [
            *identity_warnings,
            "legacy_resolver_deprecated_use_multisource_v3",
        ],
        "canonical_resolver": "resolve_multisource_identity.py",
        "canonical_input": input_path,
    }
    _write_json(output_review_payload, review_payload)

    return {
        "status": "requires_review",
        "summary": (
            "Legacy UniProt resolver is compatibility-only; re-run the canonical "
            "multi-source V3 resolver before approval or downstream design"
        ),
        "output_files": {
            "review_payload": output_review_payload,
        },
        "selected_candidate": _brief_candidates([selected])[0],
        "error": None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Resolve UniProt results into FASTA, identity JSON, and review payload"
    )
    parser.add_argument("--input", required=True, help="Full search_uniprot.py JSON output")
    parser.add_argument("--requested-target", "--target", dest="requested_target")
    parser.add_argument("--requested-variant", "--variant", dest="requested_variant", default="")
    parser.add_argument("--gene-slug", default="")
    parser.add_argument("--output-fasta", "--fasta", dest="output_fasta")
    parser.add_argument("--output-identity", "--output", dest="output_identity")
    parser.add_argument("--output-review-payload", "--review-payload", dest="output_review_payload")
    parser.add_argument("--preferred-accession", default="")
    args = parser.parse_args()
    if not args.requested_target:
        parser.error("--requested-target is required")
    if not args.output_fasta:
        parser.error("--output-fasta is required")
    if not args.output_identity:
        parser.error("--output-identity is required")
    if not args.output_review_payload:
        parser.error("--output-review-payload is required")
    gene_slug = args.gene_slug or re.sub(
        r"[^A-Za-z0-9_.-]+",
        "_",
        args.requested_target.strip().lower(),
    ).strip("_")

    try:
        result = resolve_identity(
            input_path=args.input,
            requested_target=args.requested_target,
            requested_variant=args.requested_variant,
            gene_slug=gene_slug,
            output_fasta=args.output_fasta,
            output_identity=args.output_identity,
            output_review_payload=args.output_review_payload,
            preferred_accession=args.preferred_accession,
        )
    except Exception as exc:
        result = {
            "status": "error",
            "error": str(exc),
            "fallback_allowed": False,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") in {"success", "requires_review"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
