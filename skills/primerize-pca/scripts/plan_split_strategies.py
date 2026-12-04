#!/usr/bin/env python3
"""Generate comparable PCA split strategies before final primer design.

The script is intentionally deterministic: it does not choose the final design,
it produces a review payload so the user/expert can pick one strategy before
`run_primerize.py` is called.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DNA_ALPHABET = set("ACGTN")
EVIDENCE_STORE_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "evidence_store.jsonl"
)
LEARN_FAILURE_MODES_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "learn_failure_modes.json"
)
METHOD_BOUNDARIES_PATH = (
    Path(__file__).resolve().parents[1]
    / "references"
    / "method_boundaries.v1.json"
)
METHOD_BOUNDARIES_RELATIVE_PATH = (
    "skills/primerize-pca/references/method_boundaries.v1.json"
)
METHOD_BOUNDARIES_SCHEMA = "primerize_pca_method_boundaries.v1"
REVIEW_CONTRACT_PATH = (
    Path(__file__).resolve().parents[1] / "contracts" / "review_interactions.v1.json"
)
REVIEW_CONTRACT_RELATIVE_PATH = (
    "skills/primerize-pca/contracts/review_interactions.v1.json"
)
REVIEW_CONTRACT_ID = "primerize-pca.review-interactions.v1"
LOW_GC_STRATEGY_CLAIM_ID = "claim_tbio_tm_balanced_overlap_design"
RECOMMENDATION_BASE_CLAIM_IDS = {
    "claim_dnaworks_pcr_gene_synthesis",
    "claim_integrated_algorithm_overlap_region",
    "claim_dfs_design_constraint_search",
    "claim_pca_single_gene_1500bp_boundary",
    "claim_primerize_default_60nt_boundary",
    "claim_idt_complexity_gc_repeat_boundary",
}


def _required_int(value: Any, *, field: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"method_boundaries_invalid:{field}")
    return value


def _required_fraction(value: Any, *, field: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 < float(value) < 1
    ):
        raise ValueError(f"method_boundaries_invalid:{field}")
    return float(value)


def _required_claim_ids(value: Any, *, field: str) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) or not item.strip() for item in value)
    ):
        raise ValueError(f"method_boundaries_invalid:{field}")
    normalized = [item.strip() for item in value]
    if len(normalized) != len(set(normalized)):
        raise ValueError(f"method_boundaries_invalid:{field}")
    return normalized


def _evidence_store_claim_ids() -> set[str]:
    claims: set[str] = set()
    try:
        with EVIDENCE_STORE_PATH.open(encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                record = json.loads(line)
                for claim in record.get("claims") or []:
                    if isinstance(claim, dict) and isinstance(claim.get("claim_id"), str):
                        claims.add(claim["claim_id"].strip())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("method_boundaries_evidence_store_unavailable") from exc
    return claims


def _load_method_boundaries(path: str | Path = METHOD_BOUNDARIES_PATH) -> dict[str, Any]:
    resource_path = Path(path)
    try:
        content = resource_path.read_bytes()
        raw = json.loads(content.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("method_boundaries_unavailable") from exc
    if (
        not isinstance(raw, dict)
        or set(raw)
        != {
            "schema_version",
            "method",
            "single_gene_automation",
            "oligo_design",
            "difficulty",
        }
        or raw.get("schema_version") != METHOD_BOUNDARIES_SCHEMA
        or raw.get("method") != "PCA"
    ):
        raise ValueError("method_boundaries_invalid:root")

    automation = raw.get("single_gene_automation")
    oligo = raw.get("oligo_design")
    difficulty = raw.get("difficulty")
    if not all(isinstance(item, dict) for item in (automation, oligo, difficulty)):
        raise ValueError("method_boundaries_invalid:sections")
    if set(automation) != {
        "max_length_bp",
        "direct_evidence_length_bp",
        "evidence_claim_ids",
    }:
        raise ValueError("method_boundaries_invalid:single_gene_automation")
    if set(oligo) != {
        "primerize_default_max_nt",
        "platform_window_nt",
        "evidence_claim_ids",
    }:
        raise ValueError("method_boundaries_invalid:oligo_design")
    if set(difficulty) != {
        "routine_gc_fraction",
        "homopolymer_review_threshold_bp",
        "l4_length_gt_bp",
        "evidence_claim_ids",
    }:
        raise ValueError("method_boundaries_invalid:difficulty")

    direct = automation.get("direct_evidence_length_bp")
    platform = oligo.get("platform_window_nt")
    routine_gc = difficulty.get("routine_gc_fraction")
    if not all(isinstance(item, dict) and set(item) == {"min", "max"} for item in (direct, platform, routine_gc)):
        raise ValueError("method_boundaries_invalid:ranges")

    pca_max = _required_int(
        automation.get("max_length_bp"), field="single_gene_automation.max_length_bp"
    )
    direct_min = _required_int(direct.get("min"), field="direct_evidence_length_bp.min")
    direct_max = _required_int(direct.get("max"), field="direct_evidence_length_bp.max")
    primerize_max = _required_int(
        oligo.get("primerize_default_max_nt"),
        field="oligo_design.primerize_default_max_nt",
    )
    platform_min = _required_int(platform.get("min"), field="platform_window_nt.min")
    platform_max = _required_int(platform.get("max"), field="platform_window_nt.max")
    gc_min = _required_fraction(routine_gc.get("min"), field="routine_gc_fraction.min")
    gc_max = _required_fraction(routine_gc.get("max"), field="routine_gc_fraction.max")
    homopolymer = _required_int(
        difficulty.get("homopolymer_review_threshold_bp"),
        field="difficulty.homopolymer_review_threshold_bp",
    )
    l4_boundary = _required_int(
        difficulty.get("l4_length_gt_bp"), field="difficulty.l4_length_gt_bp"
    )
    if not (
        direct_min <= direct_max <= pca_max
        and platform_min <= primerize_max <= platform_max
        and gc_min < gc_max
        and l4_boundary > pca_max
    ):
        raise ValueError("method_boundaries_invalid:inconsistent_ranges")

    claim_groups = [
        _required_claim_ids(
            automation.get("evidence_claim_ids"),
            field="single_gene_automation.evidence_claim_ids",
        ),
        _required_claim_ids(
            oligo.get("evidence_claim_ids"), field="oligo_design.evidence_claim_ids"
        ),
        _required_claim_ids(
            difficulty.get("evidence_claim_ids"), field="difficulty.evidence_claim_ids"
        ),
    ]
    missing_claims = set().union(*map(set, claim_groups)) - _evidence_store_claim_ids()
    if missing_claims:
        raise ValueError("method_boundaries_invalid:unknown_evidence_claim_ids")

    return {
        "schema_version": METHOD_BOUNDARIES_SCHEMA,
        "path": str(resource_path.resolve()),
        "relative_path": METHOD_BOUNDARIES_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
        "pca_length_boundary_bp": pca_max,
        "direct_pca_evidence_length_bp": {"min": direct_min, "max": direct_max},
        "primerize_default_max_oligo_nt": primerize_max,
        "platform_oligo_window_nt": {"min": platform_min, "max": platform_max},
        "routine_gc_fraction": {"min": gc_min, "max": gc_max},
        "difficulty_homopolymer_bp": homopolymer,
        "l4_length_gt_bp": l4_boundary,
        "evidence_claim_ids": sorted(set().union(*map(set, claim_groups))),
    }


METHOD_BOUNDARIES = _load_method_boundaries()
PCA_LENGTH_BOUNDARY_BP = METHOD_BOUNDARIES["pca_length_boundary_bp"]
PRIMERIZE_DEFAULT_MAX_OLIGO_NT = METHOD_BOUNDARIES[
    "primerize_default_max_oligo_nt"
]
PLATFORM_OLIGO_WINDOW_NT = METHOD_BOUNDARIES["platform_oligo_window_nt"]
DIRECT_PCA_EVIDENCE_LENGTH_BP = METHOD_BOUNDARIES[
    "direct_pca_evidence_length_bp"
]
ROUTINE_GC_FRACTION = METHOD_BOUNDARIES["routine_gc_fraction"]
DIFFICULTY_HOMOPOLYMER_BP = METHOD_BOUNDARIES["difficulty_homopolymer_bp"]
DIFFICULTY_L4_LENGTH_BP = METHOD_BOUNDARIES["l4_length_gt_bp"]


def _normalize_sequence(value: str) -> str:
    return re.sub(r"\s+", "", value or "").upper()


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", (value or "").strip()).strip("_").lower()
    return slug or "target_gene"


def _input_slug_from_path(input_value: str) -> str:
    if not os.path.isfile(input_value):
        return "target_gene"
    stem = os.path.splitext(os.path.basename(input_value))[0]
    stem = re.sub(
        r"(_optimized(?:_v\d+)?|_reference|_sequence(?:_identity|_candidates|_review_payload)?|_ncbi_.*|_split_.*|_primer.*)$",
        "",
        stem,
        flags=re.IGNORECASE,
    )
    return _slugify(stem)


def _safe_load_json(path: str | Path) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            value = json.load(fh)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _identity_candidate_paths(input_value: str, input_slug: str) -> list[str]:
    search_dir = os.getcwd()
    if os.path.isfile(input_value):
        search_dir = os.path.dirname(os.path.abspath(input_value)) or os.getcwd()
    paths = [
        os.path.join(search_dir, f"{input_slug}_sequence_identity.json"),
        os.path.join(search_dir, "sequence_identity.json"),
    ]
    try:
        paths.extend(
            os.path.join(search_dir, name)
            for name in sorted(os.listdir(search_dir))
            if name.endswith("_sequence_identity.json")
        )
    except OSError:
        pass
    return list(dict.fromkeys(paths))


def _identity_metadata_for_input(input_value: str, input_slug: str) -> dict[str, Any]:
    for path in _identity_candidate_paths(input_value, input_slug):
        if os.path.isfile(path):
            data = _safe_load_json(path)
            if data:
                return data
    return {}


def _collect_preferred_record_ids(identity: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for key in (
        "source_accession",
        "selected_accession",
        "accession",
        "selected_record_id",
        "sequence_accession",
    ):
        value = identity.get(key)
        if isinstance(value, str) and value.strip():
            values.append(value.strip())
    selected_candidate = identity.get("selected_candidate_id")
    if isinstance(selected_candidate, str) and selected_candidate.strip():
        values.append(selected_candidate.rsplit(":", 1)[-1].strip())
    return list(dict.fromkeys(values))


def _select_preferred_record(
    records: list[tuple[str, str]],
    preferred_ids: list[str],
) -> tuple[str, str]:
    if not records:
        return "", ""
    normalized = [item.strip().lower() for item in preferred_ids if item.strip()]
    for preferred in normalized:
        for record_id, sequence in records:
            rid = record_id.lower()
            if rid == preferred or rid.startswith(f"{preferred} ") or preferred in rid:
                return record_id, sequence
    return records[0]


def _read_input(input_value: str, preferred_ids: list[str] | None = None) -> tuple[str, str]:
    if not os.path.isfile(input_value):
        return "input_sequence", _normalize_sequence(input_value)

    records: list[tuple[str, str]] = []
    name = ""
    seq_lines: list[str] = []
    with open(input_value, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            if line.startswith(">"):
                if name and seq_lines:
                    records.append((name, "".join(seq_lines)))
                header = line[1:].strip().split()
                name = header[0] if header else ""
                seq_lines = []
                continue
            seq_lines.append(line)
    if name and seq_lines:
        records.append((name, "".join(seq_lines)))
    selected_name, selected_sequence = _select_preferred_record(records, preferred_ids or [])
    return selected_name or "target_gene", _normalize_sequence(selected_sequence)


def _sequence_checksum(sequence: str) -> str:
    return "sha256:" + hashlib.sha256(sequence.encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_local_evidence() -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not EVIDENCE_STORE_PATH.exists():
        return records
    with EVIDENCE_STORE_PATH.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def _method_matches(record: dict[str, Any], method: str) -> bool:
    tags = [str(tag).lower() for tag in record.get("method_tags") or []]
    applicability = record.get("applicability") if isinstance(record.get("applicability"), dict) else {}
    methods = [str(item).lower() for item in applicability.get("assembly_methods") or []]
    value = method.lower()
    if value in tags or value in methods or any(value in tag for tag in tags):
        return True
    for claim in record.get("claims") or []:
        if not isinstance(claim, dict):
            continue
        conditions = claim.get("conditions") if isinstance(claim.get("conditions"), dict) else {}
        condition_method = str(conditions.get("assembly_method") or "").lower()
        if condition_method == value:
            return True
        supports = [str(item) for item in claim.get("supports_decisions") or []]
        if value == "pca" and "method_conflict_check" in supports:
            return True
    return False


def _record_applies_to_length(record: dict[str, Any], gene_length: int) -> bool:
    applicability = record.get("applicability") if isinstance(record.get("applicability"), dict) else {}
    length_rule = applicability.get("sequence_length_bp") if isinstance(applicability, dict) else {}
    length_rule = length_rule if isinstance(length_rule, dict) else {}
    min_bp = int(length_rule.get("min") or 0)
    max_bp = length_rule.get("max")
    return gene_length >= min_bp and (max_bp in {None, ""} or gene_length <= int(max_bp))


def _citation_label(record: dict[str, Any]) -> str:
    source_id = str(record.get("source_id") or record.get("evidence_id") or "")
    title = str(record.get("title") or record.get("evidence_id") or "Evidence")
    year = record.get("year")
    if source_id:
        return f"{source_id}: {title}" + (f" ({year})" if year else "")
    return title


def _select_evidence_records(
    *,
    gene_length: int,
    method: str = "PCA",
    allow_remote: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    records = [
        record
        for record in _load_local_evidence()
        if str(record.get("status") or "active") == "active"
        and _method_matches(record, method)
    ]

    missing: list[str] = []
    if not records and allow_remote:
        records.extend(_remote_literature_fallback(method))

    if not records:
        missing.append(f"No local or remote evidence for {method} strategy design.")

    has_boundary = any(
        "gene_length_boundary" in set(record.get("claim_tags") or [])
        or any(
            "boundary" in str((claim or {}).get("claim_id") or "")
            for claim in record.get("claims") or []
            if isinstance(claim, dict)
        )
        for record in records
    )
    if not has_boundary:
        missing.append("No evidence-backed method boundary for PCA length limits.")

    if gene_length > PCA_LENGTH_BOUNDARY_BP:
        missing.append(
            f"Gene length {gene_length} bp exceeds current PCA automation boundary "
            f"({PCA_LENGTH_BOUNDARY_BP} bp); expert split strategy is required."
        )
    elif not any(_record_applies_to_length(record, gene_length) for record in records):
        missing.append(f"No selected evidence explicitly covers {gene_length} bp targets.")

    return records, missing


def _http_json(url: str, *, timeout: float = 8.0) -> dict[str, Any] | None:
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "AIO-DNA/1.0"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None


def _remote_literature_fallback(method: str) -> list[dict[str, Any]]:
    """Best-effort PubMed/arXiv fallback used only when local evidence is empty."""

    records: list[dict[str, Any]] = []
    query = f"{method} PCR assembly oligonucleotide design"
    params = urllib.parse.urlencode(
        {"db": "pubmed", "term": query, "retmode": "json", "retmax": "2"}
    )
    search = _http_json(
        f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?{params}"
    )
    ids = (
        ((search or {}).get("esearchresult") or {}).get("idlist")
        if isinstance(search, dict)
        else []
    )
    ids = [str(item) for item in ids or [] if str(item).strip()]
    if ids:
        summary_params = urllib.parse.urlencode(
            {"db": "pubmed", "id": ",".join(ids), "retmode": "json"}
        )
        summary = _http_json(
            f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?{summary_params}"
        )
        result = (summary or {}).get("result") if isinstance(summary, dict) else {}
        for pmid in ids:
            item = result.get(pmid) if isinstance(result, dict) else {}
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or f"PubMed evidence {pmid}")
            records.append(
                {
                    "schema_version": "evidence_record.v1",
                    "evidence_id": f"paper:pmid:{pmid}",
                    "source_type": "paper",
                    "source_id": f"PMID:{pmid}",
                    "title": title,
                    "authors": [
                        str(author.get("name"))
                        for author in item.get("authors", [])
                        if isinstance(author, dict) and author.get("name")
                    ],
                    "year": int(str(item.get("pubdate") or "0")[:4] or 0) or None,
                    "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                    "method_tags": [method, "remote_fallback"],
                    "claim_tags": ["literature_candidate"],
                    "evidence_level": "D",
                    "reliability_score": 0.35,
                    "applicability": {
                        "sequence_length_bp": {"min": 0, "max": None},
                        "assembly_methods": [method],
                        "organisms": [],
                        "kits": [],
                    },
                    "retrieved_at": _now_iso(),
                    "curated_by": "imported",
                    "status": "draft",
                    "claims": [
                        {
                            "schema_version": "evidence_claim.v1",
                            "claim_id": f"claim_remote_pubmed_{pmid}",
                            "evidence_id": f"paper:pmid:{pmid}",
                            "claim_type": "method_support",
                            "claim_text": (
                                "Remote PubMed fallback candidate; needs expert "
                                "curation before it can support ordering."
                            ),
                            "structured_value": {"query": query},
                            "conditions": {"assembly_method": method},
                            "supports_decisions": ["literature_triage"],
                            "confidence": 0.3,
                            "requires_expert_review": True,
                        }
                    ],
                }
            )

    if records:
        return records

    # arXiv rarely carries wet-lab protocols, but it is useful as a transparent
    # last resort for automation/design-method metadata during research mode.
    arxiv_url = (
        "https://export.arxiv.org/api/query?"
        + urllib.parse.urlencode({"search_query": f"all:{query}", "start": 0, "max_results": 1})
    )
    try:
        request = urllib.request.Request(arxiv_url, headers={"User-Agent": "AIO-DNA/1.0"})
        with urllib.request.urlopen(request, timeout=8) as response:
            root = ET.fromstring(response.read())
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entry = root.find("atom:entry", ns)
        if entry is not None:
            title = " ".join(entry.findtext("atom:title", default="", namespaces=ns).split())
            arxiv_id = entry.findtext("atom:id", default="", namespaces=ns)
            records.append(
                {
                    "schema_version": "evidence_record.v1",
                    "evidence_id": f"paper:arxiv:{hashlib.sha1(arxiv_id.encode()).hexdigest()[:10]}",
                    "source_type": "paper",
                    "source_id": arxiv_id or "arXiv",
                    "title": title or "arXiv fallback evidence",
                    "authors": [],
                    "year": None,
                    "url": arxiv_id,
                    "method_tags": [method, "remote_fallback"],
                    "claim_tags": ["literature_candidate"],
                    "evidence_level": "D",
                    "reliability_score": 0.25,
                    "applicability": {
                        "sequence_length_bp": {"min": 0, "max": None},
                        "assembly_methods": [method],
                    },
                    "retrieved_at": _now_iso(),
                    "curated_by": "imported",
                    "status": "draft",
                    "claims": [],
                }
            )
    except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError):
        return records
    finally:
        time.sleep(0)
    return records


def _collect_claims(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    for record in records:
        for claim in record.get("claims") or []:
            if isinstance(claim, dict):
                claims.append(claim)
    return claims


def _build_evidence_pack(
    *,
    gene_id: str,
    gene_length: int,
    host: str,
    vector: str,
    records: list[dict[str, Any]],
    missing_evidence: list[str],
) -> dict[str, Any]:
    claims = _collect_claims(records)
    decision_support_counts: dict[str, int] = {}
    for claim in claims:
        for decision in claim.get("supports_decisions") or []:
            key = str(decision)
            decision_support_counts[key] = decision_support_counts.get(key, 0) + 1
    source_type_counts: dict[str, int] = {}
    evidence_level_counts: dict[str, int] = {}
    for record in records:
        source_type = str(record.get("source_type") or "unknown")
        level = str(record.get("evidence_level") or "D")
        source_type_counts[source_type] = source_type_counts.get(source_type, 0) + 1
        evidence_level_counts[level] = evidence_level_counts.get(level, 0) + 1
    citations = []
    for record in records:
        record_claim_ids = [
            str(claim.get("claim_id"))
            for claim in record.get("claims") or []
            if isinstance(claim, dict) and claim.get("claim_id")
        ]
        citations.append(
            {
                "evidence_id": record.get("evidence_id"),
                "claim_ids": record_claim_ids,
                "evidence_level": record.get("evidence_level", "D"),
                "citation_label": _citation_label(record),
                "decision_support": sorted(
                    {
                        decision
                        for claim in record.get("claims") or []
                        if isinstance(claim, dict)
                        for decision in claim.get("supports_decisions", [])
                    }
                ),
            }
        )
    return {
        "schema_version": "evidence_pack.v1",
        "evidence_pack_id": f"evpack_{_slugify(gene_id)}_{int(time.time())}",
        "query_context": {
            "target": gene_id,
            "confirmed_variant": gene_id,
            "assembly_method_candidates": ["PCA"],
            "vector": vector or "unspecified",
            "host": host or "unspecified",
            "gene_length_bp": gene_length,
        },
        "included_evidence_ids": [
            str(record.get("evidence_id")) for record in records if record.get("evidence_id")
        ],
        "claims_used": [
            str(claim.get("claim_id")) for claim in claims if claim.get("claim_id")
        ],
        "evidence_summary": {
            "record_count": len(records),
            "claim_count": len(claims),
            "active_record_count": sum(
                1 for record in records if str(record.get("status") or "active") == "active"
            ),
            "source_type_counts": source_type_counts,
            "evidence_level_counts": evidence_level_counts,
            "decision_support_counts": dict(sorted(decision_support_counts.items())),
            "has_remote_fallback": any(
                "remote_fallback" in set(record.get("method_tags") or [])
                for record in records
            ),
        },
        "missing_evidence": missing_evidence,
        "citations": citations,
        "generated_at": _now_iso(),
    }


def _load_learn_failure_modes() -> list[dict[str, Any]]:
    try:
        with LEARN_FAILURE_MODES_PATH.open(encoding="utf-8") as fh:
            value = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _learn_rules(evidence_claim_ids: list[str]) -> dict[str, Any]:
    available_claims = set(evidence_claim_ids)
    failure_modes = []
    for item in _load_learn_failure_modes():
        claim_ids = [
            str(claim_id)
            for claim_id in item.get("evidence_claim_ids") or []
            if str(claim_id).strip()
        ]
        missing_claims = [claim_id for claim_id in claim_ids if claim_id not in available_claims]
        failure_modes.append(
            {
                **item,
                "evidence_status": "supported" if not missing_claims else "needs_evidence",
                "missing_evidence_claim_ids": missing_claims,
            }
        )

    required_modes = [
        "no_pca_band",
        "nonspecific_band",
        "low_colony_yield",
        "sequence_mismatch",
        "device_interruption",
    ]
    covered_modes = [
        str(item.get("mode_id"))
        for item in failure_modes
        if str(item.get("mode_id") or "").strip()
    ]
    return {
        "schema_version": "pca_test_learn_rules.v1",
        "required_modes": required_modes,
        "covered_modes": covered_modes,
        "missing_modes": [mode for mode in required_modes if mode not in covered_modes],
        "failure_modes": failure_modes,
    }


def _gc_fraction(sequence: str) -> float:
    if not sequence:
        return 0.0
    return (sequence.count("G") + sequence.count("C")) / len(sequence)


def _max_homopolymer(sequence: str) -> int:
    best = 0
    current = 0
    prev = ""
    for base in sequence:
        current = current + 1 if base == prev else 1
        prev = base
        best = max(best, current)
    return best


def _repeat_risk(sequence: str) -> str:
    if re.search(r"([ACGT]{4,12})\1{2,}", sequence):
        return "high"
    if re.search(r"([ACGT]{3,8})\1{2,}", sequence):
        return "medium"
    return "low"


def _difficulty_report(
    *,
    gene_id: str,
    sequence: str,
    evidence_claim_ids: list[str],
) -> dict[str, Any]:
    length = len(sequence)
    gc = _gc_fraction(sequence)
    max_poly = _max_homopolymer(sequence)
    repeat_risk = _repeat_risk(sequence)
    if length > DIFFICULTY_L4_LENGTH_BP:
        grade = "L4"
    elif length > PCA_LENGTH_BOUNDARY_BP:
        grade = "L3"
    elif (
        gc < ROUTINE_GC_FRACTION["min"]
        or gc > ROUTINE_GC_FRACTION["max"]
        or max_poly >= DIFFICULTY_HOMOPOLYMER_BP
        or repeat_risk == "high"
    ):
        grade = "L2"
    else:
        grade = "L1"
    expert_points = []
    if length > PCA_LENGTH_BOUNDARY_BP:
        expert_points.append("The target exceeds the current single-gene PCA automation boundary; expert confirmation of a hierarchical or alternative strategy is required.")
    if repeat_risk != "low":
        expert_points.append("Repeat-sequence risk is present; expert review of split boundaries is recommended.")
    if gc < ROUTINE_GC_FRACTION["min"] or gc > ROUTINE_GC_FRACTION["max"]:
        expert_points.append("Overall GC content falls outside the routine window; review Tm and PCR conditions.")
    return {
        "schema_version": "difficulty_report.v1",
        "gene_id": gene_id,
        "gene_length_bp": length,
        "gc_fraction": round(gc, 4),
        "max_homopolymer_bp": max_poly,
        "repeat_risk": repeat_risk,
        "difficulty_grade": grade,
        "method_boundary": {
            "pca_single_gene_supported": length <= PCA_LENGTH_BOUNDARY_BP,
            "pca_single_gene_max_bp": PCA_LENGTH_BOUNDARY_BP,
            "requires_hierarchical_strategy": length > PCA_LENGTH_BOUNDARY_BP,
        },
        "expert_review_points": expert_points,
        "evidence_claim_ids": evidence_claim_ids,
    }


def _estimate_count(length: int, oligo_length: int, overlap: int) -> int:
    if length <= 0:
        return 0
    if length <= oligo_length:
        return 1
    step = max(1, oligo_length - overlap)
    return 1 + math.ceil((length - oligo_length) / step)


def _risk_label(strategy_id: str, count: int, overlap: int) -> str:
    if strategy_id == "conservative":
        return "low"
    if overlap < 20 or count <= 10:
        return "medium-high"
    return "medium"


def _base_strategies() -> list[dict[str, Any]]:
    return [
        {
            "id": "conservative",
            "name": "Conservative high-overlap PCA split",
            "oligo_length_bp": 50,
            "overlap_bp": 26,
            "tm_target_c": 64,
            "primerize_params": {"min_tm": 62.0, "min_length": 42, "max_length": 50},
            "advantages": ["Longer overlaps", "Shorter individual oligos", "More tolerant of PCR conditions"],
            "risks": ["More oligos", "Slightly more order lines and assembly rounds"],
            "best_for": "Initial validation or short-gene assembly where success rate is the priority",
            "recommendation": "Success-rate priority candidate",
        },
        {
            "id": "balanced",
            "name": "Balanced PCA split",
            "oligo_length_bp": 56,
            "overlap_bp": 22,
            "tm_target_c": 62,
            "primerize_params": {"min_tm": 60.0, "min_length": 45, "max_length": 56},
            "advantages": ["Balances oligo count and overlap length", "Fits routine PCA parameter windows", "Simplifies downstream ordering and QC"],
            "risks": ["Local high-GC regions may still increase Tm dispersion"],
            "best_for": "Single-gene targets whose length, GC, and complexity are all within routine windows",
            "recommendation": "Balanced-parameter candidate",
        },
        {
            "id": "compact",
            "name": "Compact low-count PCA split",
            "oligo_length_bp": 60,
            "overlap_bp": 18,
            "tm_target_c": 60,
            "primerize_params": {"min_tm": 58.0, "min_length": 48, "max_length": 60},
            "advantages": ["Fewer expected oligos", "Fewer order lines", "Shorter assembly hierarchy"],
            "risks": ["Shorter overlaps", "Greater sensitivity to annealing conditions", "Dimer and local-failure risks require focused review"],
            "best_for": "Cost- or count-sensitive work that can accommodate more PCR-condition optimization",
            "recommendation": "Cost-priority candidate",
        },
        {
            "id": "high_tm",
            "name": "High-Tm stability split",
            "oligo_length_bp": 58,
            "overlap_bp": 27,
            "tm_target_c": 66,
            "primerize_params": {"min_tm": 64.0, "min_length": 46, "max_length": 58},
            "advantages": ["Prioritizes annealing stability", "Suitable for locally low-GC regions"],
            "risks": ["May increase Tm dispersion", "Some regions may require longer oligos"],
            "best_for": "Alternative for sequences with locally high AT content",
            "recommendation": "Low-GC condition candidate",
        },
        {
            "id": "uniform",
            "name": "Uniform-length split",
            "oligo_length_bp": 54,
            "overlap_bp": 24,
            "tm_target_c": 62,
            "primerize_params": {"min_tm": 60.0, "min_length": 50, "max_length": 54},
            "advantages": ["More uniform length distribution", "Simplifies order review"],
            "risks": ["Less tuning flexibility", "May sacrifice local Tm optimization"],
            "best_for": "Work requiring consistent order specifications and clean report presentation",
            "recommendation": "Specification-consistency candidate",
        },
    ]


def _strategy_entries_for_difficulty(
    *,
    count: int,
    difficulty: dict[str, Any],
) -> list[dict[str, Any]]:
    entries = _base_strategies()
    gc_fraction = float(difficulty.get("gc_fraction") or 0.0)
    repeat_risk = str(difficulty.get("repeat_risk") or "unknown")
    max_homopolymer = int(difficulty.get("max_homopolymer_bp") or 0)
    if (
        str(difficulty.get("difficulty_grade") or "") == "L2"
        and gc_fraction < ROUTINE_GC_FRACTION["min"]
        and repeat_risk != "high"
        and max_homopolymer < DIFFICULTY_HOMOPOLYMER_BP
    ):
        # Keep the evidence-matched low-GC candidate inside even a two-option review.
        by_id = {str(entry["id"]): entry for entry in entries}
        ordered_ids = ["conservative", "high_tm", "balanced", "compact", "uniform"]
        entries = [by_id[strategy_id] for strategy_id in ordered_ids]
    return entries[:count]


def _recommendation_decision(
    *,
    strategies: list[dict[str, Any]],
    evidence_pack: dict[str, Any],
    difficulty: dict[str, Any],
    evidence_gate: dict[str, Any],
) -> dict[str, Any]:
    """Select a target-neutral candidate only when its rule is evidence-covered."""

    claims_used = {
        str(claim_id)
        for claim_id in evidence_pack.get("claims_used") or []
        if str(claim_id).strip()
    }
    summary = evidence_pack.get("evidence_summary") or {}
    available_ids = {
        str(strategy.get("id"))
        for strategy in strategies
        if str(strategy.get("id") or "").strip()
    }
    gene_length = int(difficulty.get("gene_length_bp") or 0)
    gc_fraction = float(difficulty.get("gc_fraction") or 0.0)
    difficulty_grade = str(difficulty.get("difficulty_grade") or "unknown")
    repeat_risk = str(difficulty.get("repeat_risk") or "unknown")
    max_homopolymer = int(difficulty.get("max_homopolymer_bp") or 0)
    inputs = {
        "gene_length_bp": gene_length,
        "gc_fraction": gc_fraction,
        "difficulty_grade": difficulty_grade,
        "repeat_risk": repeat_risk,
        "max_homopolymer_bp": max_homopolymer,
        "routine_gc_fraction": ROUTINE_GC_FRACTION,
        "evidence_gate_allows_ordering": bool(evidence_gate.get("allows_ordering")),
        "active_evidence_record_count": int(summary.get("active_record_count") or 0),
    }

    def no_recommendation(
        *,
        rule_id: str,
        reason: str,
        required_claim_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        required = required_claim_ids or set()
        return {
            "schema_version": "pca_strategy_recommendation.v1",
            "status": "not_recommended",
            "strategy_id": None,
            "rule_id": rule_id,
            "reason": reason,
            "inputs": inputs,
            "required_evidence_claim_ids": sorted(required),
            "missing_evidence_claim_ids": sorted(required - claims_used),
        }

    if not evidence_gate.get("allows_ordering"):
        return no_recommendation(
            rule_id="evidence_gate_closed",
            reason="The evidence gate or PCA method boundary did not pass; no automatic recommendation is assigned.",
        )

    missing_base_claims = RECOMMENDATION_BASE_CLAIM_IDS - claims_used
    if int(summary.get("active_record_count") or 0) <= 0 or missing_base_claims:
        return no_recommendation(
            rule_id="recommendation_evidence_incomplete",
            reason="Current evidence does not fully cover length, GC/complexity, and split-parameter decisions; no automatic recommendation is assigned.",
            required_claim_ids=RECOMMENDATION_BASE_CLAIM_IDS,
        )

    if difficulty_grade not in {"L1", "L2"}:
        return no_recommendation(
            rule_id="difficulty_outside_single_gene_rules",
            reason="Target difficulty exceeds the current deterministic single-gene recommendation rules; no automatic recommendation is assigned.",
            required_claim_ids=RECOMMENDATION_BASE_CLAIM_IDS,
        )

    direct_min = DIRECT_PCA_EVIDENCE_LENGTH_BP["min"]
    direct_max = DIRECT_PCA_EVIDENCE_LENGTH_BP["max"]
    if gene_length < direct_min:
        return no_recommendation(
            rule_id="length_below_direct_evidence_window",
            reason=(
                f"Target length {gene_length} bp is below the current direct-PCA evidence-window minimum "
                f"of {direct_min} bp; no automatic recommendation is assigned."
            ),
            required_claim_ids=RECOMMENDATION_BASE_CLAIM_IDS,
        )

    required_claim_ids = set(RECOMMENDATION_BASE_CLAIM_IDS)
    if difficulty_grade == "L2":
        if repeat_risk == "high" or max_homopolymer >= DIFFICULTY_HOMOPOLYMER_BP:
            strategy_id = "conservative"
            rule_id = "repeat_or_homopolymer_l2_conservative"
            reason = "Repeat or homopolymer features triggered L2; select the conservative candidate with longer overlaps and shorter oligos."
        elif gc_fraction < ROUTINE_GC_FRACTION["min"]:
            required_claim_ids.add(LOW_GC_STRATEGY_CLAIM_ID)
            if LOW_GC_STRATEGY_CLAIM_ID not in claims_used:
                return no_recommendation(
                    rule_id="low_gc_strategy_evidence_incomplete",
                    reason="Low GC triggered L2, but current evidence does not cover the high-Tm candidate; no automatic recommendation is assigned.",
                    required_claim_ids=required_claim_ids,
                )
            strategy_id = "high_tm"
            rule_id = "low_gc_l2_high_tm"
            reason = "GC is below the routine window and triggered L2; select the candidate with longer overlaps and a higher target Tm."
        elif gc_fraction > ROUTINE_GC_FRACTION["max"]:
            strategy_id = "conservative"
            rule_id = "high_gc_l2_conservative"
            reason = "GC is above the routine window and triggered L2; select the conservative candidate with longer overlaps and shorter oligos."
        else:
            return no_recommendation(
                rule_id="l2_trigger_not_covered",
                reason="The L2 difficulty does not match a currently explainable GC, repeat, or homopolymer rule; no automatic recommendation is assigned.",
                required_claim_ids=required_claim_ids,
            )
    elif gene_length > direct_max:
        strategy_id = "conservative"
        rule_id = "upper_boundary_conservative"
        reason = (
            f"Target length exceeds the {direct_max} bp direct-PCA evidence window but remains within "
            f"the {PCA_LENGTH_BOUNDARY_BP} bp automation boundary; select the conservative candidate."
        )
    else:
        strategy_id = "balanced"
        rule_id = "routine_l1_balanced"
        reason = (
            "Length is within the direct-PCA evidence window, and GC, repeat, and homopolymer metrics are all L1; "
            "select the balanced-parameter candidate."
        )

    if strategy_id not in available_ids:
        return no_recommendation(
            rule_id="rule_candidate_not_generated",
            reason=f"Rule-selected candidate {strategy_id} is not present in this strategy set; no automatic recommendation is assigned.",
            required_claim_ids=required_claim_ids,
        )

    return {
        "schema_version": "pca_strategy_recommendation.v1",
        "status": "recommended",
        "strategy_id": strategy_id,
        "rule_id": rule_id,
        "reason": reason,
        "inputs": inputs,
        "required_evidence_claim_ids": sorted(required_claim_ids),
        "missing_evidence_claim_ids": [],
    }


def _strategy_scores(
    *,
    strategy_id: str,
    count: int,
    overlap: int,
    difficulty_grade: str,
) -> dict[str, Any]:
    success_proxy = 86
    if strategy_id == "conservative":
        success_proxy += 7
    if strategy_id == "compact":
        success_proxy -= 7
    if overlap < 20:
        success_proxy -= 5
    if difficulty_grade in {"L2", "L3"}:
        success_proxy -= 8
    return {
        "success_proxy": max(0, min(100, success_proxy)),
        "cost_proxy": max(1, count),
        "risk_score": {"low": 20, "medium": 45, "medium-high": 65}.get(
            _risk_label(strategy_id, count, overlap),
            50,
        ),
    }


def _build_strategy(
    entry: dict[str, Any],
    gene_length: int,
    index: int,
    *,
    evidence_claim_ids: list[str],
    citations: list[dict[str, Any]],
    difficulty_grade: str,
) -> dict[str, Any]:
    oligo_length = int(entry["oligo_length_bp"])
    overlap = int(entry["overlap_bp"])
    count = _estimate_count(gene_length, oligo_length, overlap)
    step = max(1, oligo_length - overlap)
    risk_level = _risk_label(str(entry["id"]), count, overlap)
    return {
        **entry,
        "rank": index,
        "estimated_oligo_count": count,
        "estimated_fragment_count": count,
        "estimated_length_range_bp": {
            "min": min(oligo_length, gene_length) if gene_length else 0,
            "max": min(oligo_length, gene_length) if gene_length else 0,
        },
        "step_bp": step,
        "risk_level": risk_level,
        "scores": _strategy_scores(
            strategy_id=str(entry["id"]),
            count=count,
            overlap=overlap,
            difficulty_grade=difficulty_grade,
        ),
        "evidence_claim_ids": evidence_claim_ids,
        "citations": citations,
        "review_required": True,
    }


def _evidence_gate(
    *,
    evidence_pack: dict[str, Any],
    difficulty: dict[str, Any],
) -> dict[str, Any]:
    missing = list(evidence_pack.get("missing_evidence") or [])
    claims_used = set(evidence_pack.get("claims_used") or [])
    if len(claims_used) < 6:
        missing.append("Evidence pack must include at least 6 curated claims before ordering.")
    if "claim_primerize_default_60nt_boundary" not in claims_used:
        missing.append("Missing Primerize/tool-boundary evidence for oligo length decisions.")
    if "claim_pca_learn_requires_failure_modes" not in claims_used:
        missing.append("Missing Test/Learn failure-mode evidence for downstream execution.")
    pca_supported = bool(
        (difficulty.get("method_boundary") or {}).get("pca_single_gene_supported")
    )
    allows = bool(evidence_pack.get("included_evidence_ids")) and not missing and pca_supported
    reason = (
        "The evidence pack covers the PCA method, length boundary, and Primerize design; order review is allowed."
        if allows
        else "Evidence or method-boundary support is insufficient; automatic entry to ordering or device execution is not allowed."
    )
    return {
        "schema_version": "evidence_gate.v1",
        "allows_ordering": allows,
        "allows_device_execution": allows,
        "reason": reason,
        "missing_evidence": missing,
        "minimum_required_level": "C",
    }


def _tool_boundary_report(strategies: list[dict[str, Any]], evidence_claim_ids: list[str]) -> dict[str, Any]:
    max_oligo_nt = max(
        [int(strategy.get("oligo_length_bp") or 0) for strategy in strategies] or [0]
    )
    over_default = [
        str(strategy.get("id"))
        for strategy in strategies
        if int(strategy.get("oligo_length_bp") or 0) > PRIMERIZE_DEFAULT_MAX_OLIGO_NT
    ]
    relevant_claim_ids = [
        claim_id
        for claim_id in evidence_claim_ids
        if claim_id
        in {
            "claim_primerize_default_60nt_boundary",
            "claim_platform_40_80bp_window_requires_review_above_60",
            "claim_oligo_preparation_65mer_validation",
        }
    ]
    return {
        "schema_version": "primerize_tool_boundary.v1",
        "primerize_default_max_oligo_nt": PRIMERIZE_DEFAULT_MAX_OLIGO_NT,
        "platform_oligo_window_nt": PLATFORM_OLIGO_WINDOW_NT,
        "strategy_max_oligo_nt": max_oligo_nt,
        "strategies_exceeding_default": over_default,
        "all_strategies_within_primerize_default": not over_default,
        "requires_self_splitter_above_nt": PRIMERIZE_DEFAULT_MAX_OLIGO_NT,
        "fork_or_self_splitter_status": "not_enabled_for_device_execution",
        "decision": (
            "use_primerize_within_60nt"
            if not over_default
            else "requires_expert_review_or_self_splitter"
        ),
        "evidence_claim_ids": relevant_claim_ids,
    }


def _strategy_comparison_payload(
    *,
    gene_id: str,
    gene_length: int,
    recommended_strategy_id: str | None,
    recommendation_basis: dict[str, Any],
    strategies: list[dict[str, Any]],
    evidence_pack: dict[str, Any],
    difficulty: dict[str, Any],
    evidence_gate: dict[str, Any],
    tool_boundary: dict[str, Any],
    learn_rules: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": "assembly_strategy_comparison.v1",
        "target": gene_id,
        "evidence_pack_id": evidence_pack["evidence_pack_id"],
        "recommended_strategy_id": recommended_strategy_id,
        "recommendation_basis": recommendation_basis,
        "gene_length_bp": gene_length,
        "difficulty_grade": difficulty["difficulty_grade"],
        "strategies": [
            {
                "strategy_id": strategy["id"],
                "label": strategy["name"],
                "assembly_method": "PCA",
                "parameters": {
                    "oligo_length_range": [
                        max(1, strategy["oligo_length_bp"] - 5),
                        strategy["oligo_length_bp"],
                    ],
                    "overlap_range": [
                        max(1, strategy["overlap_bp"] - 2),
                        strategy["overlap_bp"] + 2,
                    ],
                    "tm_target": strategy["tm_target_c"],
                    "primerize_params": strategy["primerize_params"],
                },
                "metrics": {
                    "oligo_count": strategy["estimated_oligo_count"],
                    "length_min": strategy["estimated_length_range_bp"]["min"],
                    "length_max": strategy["estimated_length_range_bp"]["max"],
                    "risk_score": strategy["scores"]["risk_score"],
                    "cost_proxy": strategy["scores"]["cost_proxy"],
                    "success_proxy": strategy["scores"]["success_proxy"],
                },
                "evidence_claim_ids": strategy["evidence_claim_ids"],
                "review_required": strategy["review_required"],
            }
            for strategy in strategies
        ],
        "expert_review_points": difficulty.get("expert_review_points") or [],
        "evidence_gate": evidence_gate,
        "tool_boundary": tool_boundary,
        "learn_rules": {
            "schema_version": learn_rules.get("schema_version"),
            "covered_modes": learn_rules.get("covered_modes") or [],
            "missing_modes": learn_rules.get("missing_modes") or [],
        },
    }


def _render_strategy_report(
    *,
    gene_id: str,
    gene_length: int,
    evidence_pack: dict[str, Any],
    difficulty: dict[str, Any],
    strategies: list[dict[str, Any]],
    recommended_strategy_id: str | None,
    recommendation_basis: dict[str, Any],
    evidence_gate: dict[str, Any],
    tool_boundary: dict[str, Any],
    learn_rules: dict[str, Any],
) -> str:
    citations = evidence_pack.get("citations") or []
    citation_lines = [
        f"- [{item.get('evidence_level')}] {item.get('citation_label')}"
        for item in citations
    ]
    if not citation_lines:
        citation_lines = ["- No evidence is currently available. Add evidence before proceeding to ordering or device execution."]
    evidence_summary = evidence_pack.get("evidence_summary") or {}

    strategy_sections = []
    for strategy in strategies:
        citation_refs = ", ".join(strategy.get("evidence_claim_ids") or []) or "None"
        strategy_sections.append(
            "\n".join(
                [
                    f"### {strategy['name']}",
                    f"- strategy_id: `{strategy['id']}`",
                    f"- oligo length: {strategy['oligo_length_bp']} bp",
                    f"- overlap: {strategy['overlap_bp']} bp",
                    f"- target Tm: {strategy['tm_target_c']} C",
                    f"- estimated oligo count: {strategy['estimated_oligo_count']}",
                    f"- risk: {strategy['risk_level']}",
                    f"- evidence claims: {citation_refs}",
                    f"- best for: {strategy['best_for']}",
                ]
            )
        )
    learn_sections = []
    for mode in learn_rules.get("failure_modes") or []:
        action_lines = [
            f"  - {action}"
            for action in mode.get("recommended_actions") or []
            if str(action).strip()
        ]
        learn_sections.append(
            "\n".join(
                [
                    f"### {mode.get('label') or mode.get('mode_id')}",
                    f"- mode_id: `{mode.get('mode_id')}`",
                    f"- trigger: {mode.get('trigger')}",
                    f"- evidence_status: {mode.get('evidence_status')}",
                    "- recommended actions:",
                    *(action_lines or ["  - Additional Test/Learn actions are required."]),
                ]
            )
        )

    return "\n\n".join(
        [
            "# Evidence-Based DNA Assembly Strategy Report",
            "## 1. Target and Inputs",
            f"- Target gene/variant: {gene_id}",
            f"- Sequence length: {gene_length} bp",
            "- Preferred method: PCA",
            "## 2. Evidence-Pack Summary",
            f"- evidence_pack_id: `{evidence_pack['evidence_pack_id']}`",
            f"- records: {evidence_summary.get('record_count', len(citations))}",
            f"- claims: {evidence_summary.get('claim_count', len(evidence_pack.get('claims_used') or []))}",
            f"- evidence levels: {evidence_summary.get('evidence_level_counts') or {}}",
            *citation_lines,
            "## 3. Sequence and Complexity Assessment",
            f"- difficulty_grade: {difficulty['difficulty_grade']}",
            f"- GC fraction: {difficulty['gc_fraction']}",
            f"- max homopolymer: {difficulty['max_homopolymer_bp']} bp",
            f"- repeat risk: {difficulty['repeat_risk']}",
            "## 4. Assembly-Method Boundary Assessment",
            f"- PCA single-gene supported: {difficulty['method_boundary']['pca_single_gene_supported']}",
            f"- PCA automation max: {difficulty['method_boundary']['pca_single_gene_max_bp']} bp",
            f"- evidence gate: {evidence_gate['reason']}",
            "## 5. Primerize / Oligo Tool Boundary",
            f"- Primerize default max oligo: {tool_boundary['primerize_default_max_oligo_nt']} nt",
            f"- Platform oligo window: {tool_boundary['platform_oligo_window_nt']['min']}-{tool_boundary['platform_oligo_window_nt']['max']} nt",
            f"- strategy max oligo: {tool_boundary['strategy_max_oligo_nt']} nt",
            f"- decision: {tool_boundary['decision']}",
            "## 6. Strategy Candidates",
            "\n\n".join(strategy_sections),
            "## 7. Test/Learn Failure Modes",
            "\n\n".join(learn_sections) or "- No Test/Learn failure modes are currently available.",
            "## 8. Scoring and Recommendation",
            (
                f"- recommended_strategy_id: `{recommended_strategy_id}`"
                if recommended_strategy_id
                else "- recommended_strategy_id: none"
            ),
            f"- recommendation status: {recommendation_basis['status']}",
            f"- recommendation rule: {recommendation_basis['rule_id']}",
            f"- recommendation reason: {recommendation_basis['reason']}",
            f"- ordering allowed: {evidence_gate['allows_ordering']}",
            f"- device execution allowed: {evidence_gate['allows_device_execution']}",
            "## 9. Downstream Deliverables",
            "- evidence_pack.json",
            "- difficulty_report.json",
            "- strategy_comparison.json",
            "- strategy_report.md",
            "## 10. Evidence Citations",
            "\n".join(citation_lines),
        ]
    )


def _write_json(path: str | Path, payload: dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)


def _file_artifact(
    path: str | Path,
    *,
    role: str,
    schema_version: str,
) -> dict[str, Any]:
    resolved = Path(path).resolve()
    content = resolved.read_bytes()
    return {
        "role": role,
        "path": str(resolved),
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
        "schema_version": schema_version,
        "size_bytes": len(content),
    }


def _review_interaction() -> tuple[dict[str, Any], dict[str, str]]:
    try:
        content = REVIEW_CONTRACT_PATH.read_bytes()
        contract = json.loads(content.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("strategy_review_contract_unavailable") from exc
    interaction = (contract.get("interactions") or {}).get("strategy_selection")
    producer_options = (
        interaction.get("producer_bound_options")
        if isinstance(interaction, dict)
        else None
    )
    if (
        contract.get("schema_version") != "skill_interaction_contract.v1"
        or contract.get("contract_id") != REVIEW_CONTRACT_ID
        or contract.get("owner_skill") != "primerize-pca"
        or not isinstance(interaction, dict)
        or interaction.get("kind") != "review"
        or interaction.get("review_type") != "assembly_strategy_review"
        or not isinstance(producer_options, dict)
        or producer_options.get("schema_version")
        != "skill_producer_bound_review_options.v1"
    ):
        raise ValueError("strategy_review_contract_invalid")
    binding = {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": REVIEW_CONTRACT_ID,
        "interaction_id": "strategy_selection",
        "owner_skill": "primerize-pca",
        "path": REVIEW_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }
    return interaction, binding


def main() -> None:
    parser = argparse.ArgumentParser(description="Plan PCA split strategy candidates")
    parser.add_argument("--input", required=True, help="Optimized DNA sequence or FASTA path")
    parser.add_argument("--count", type=int, default=3, help="Number of strategies to generate")
    parser.add_argument("--output", default="", help="Optional JSON output path")
    parser.add_argument("--gene-name", default="", help="Optional display gene name")
    parser.add_argument("--host", default="", help="Optional expression host for evidence context")
    parser.add_argument("--vector", default="", help="Optional vector name for evidence context")
    parser.add_argument(
        "--allow-remote-evidence",
        action="store_true",
        help="Use PubMed/arXiv fallback if local evidence is empty",
    )
    args = parser.parse_args()

    input_slug = _input_slug_from_path(args.input)
    identity_metadata = _identity_metadata_for_input(args.input, input_slug)
    preferred_ids = _collect_preferred_record_ids(identity_metadata)
    gene_id, sequence = _read_input(args.input, preferred_ids=preferred_ids)
    sequence = _normalize_sequence(sequence)
    if args.gene_name:
        gene_id = args.gene_name
    elif identity_metadata.get("requested_target") or identity_metadata.get("requested_variant"):
        gene_id = str(
            identity_metadata.get("requested_target")
            or identity_metadata.get("requested_variant")
        )

    invalid = sorted(set(sequence) - DNA_ALPHABET)
    if invalid or len(sequence) < 30:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": (
                        f"Invalid DNA sequence characters: {''.join(invalid)}"
                        if invalid
                        else "Sequence is too short for PCA split strategy planning"
                    ),
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    evidence_records, missing_evidence = _select_evidence_records(
        gene_length=len(sequence),
        method="PCA",
        allow_remote=bool(args.allow_remote_evidence),
    )
    evidence_pack = _build_evidence_pack(
        gene_id=gene_id,
        gene_length=len(sequence),
        host=args.host,
        vector=args.vector,
        records=evidence_records,
        missing_evidence=missing_evidence,
    )
    evidence_claim_ids = list(evidence_pack.get("claims_used") or [])
    difficulty = _difficulty_report(
        gene_id=gene_id,
        sequence=sequence,
        evidence_claim_ids=evidence_claim_ids,
    )
    evidence_gate = _evidence_gate(
        evidence_pack=evidence_pack,
        difficulty=difficulty,
    )

    count = min(max(args.count, 2), 5)
    citations = list(evidence_pack.get("citations") or [])
    strategies = [
        _build_strategy(
            entry,
            len(sequence),
            index + 1,
            evidence_claim_ids=evidence_claim_ids,
            citations=citations,
            difficulty_grade=str(difficulty.get("difficulty_grade") or "L1"),
        )
        for index, entry in enumerate(
            _strategy_entries_for_difficulty(count=count, difficulty=difficulty)
        )
    ]
    tool_boundary = _tool_boundary_report(strategies, evidence_claim_ids)
    learn_rules = _learn_rules(evidence_claim_ids)
    recommendation_basis = _recommendation_decision(
        strategies=strategies,
        evidence_pack=evidence_pack,
        difficulty=difficulty,
        evidence_gate=evidence_gate,
    )
    recommended_strategy_id = recommendation_basis.get("strategy_id")
    strategy_comparison = _strategy_comparison_payload(
        gene_id=gene_id,
        gene_length=len(sequence),
        recommended_strategy_id=recommended_strategy_id,
        recommendation_basis=recommendation_basis,
        strategies=strategies,
        evidence_pack=evidence_pack,
        difficulty=difficulty,
        evidence_gate=evidence_gate,
        tool_boundary=tool_boundary,
        learn_rules=learn_rules,
    )
    strategy_report = _render_strategy_report(
        gene_id=gene_id,
        gene_length=len(sequence),
        evidence_pack=evidence_pack,
        difficulty=difficulty,
        strategies=strategies,
        recommended_strategy_id=recommended_strategy_id,
        recommendation_basis=recommendation_basis,
        evidence_gate=evidence_gate,
        tool_boundary=tool_boundary,
        learn_rules=learn_rules,
    )

    interaction, review_binding = _review_interaction()
    output_files: dict[str, str] = {}
    method_boundaries_ref = {
        "path": METHOD_BOUNDARIES["path"],
        "sha256": METHOD_BOUNDARIES["sha256"],
        "schema_version": METHOD_BOUNDARIES["schema_version"],
        "evidence_claim_ids": METHOD_BOUNDARIES["evidence_claim_ids"],
    }
    payload = {
        "schema_version": "assembly_strategy_review.v2",
        "status": "success",
        "review_type": "assembly_strategy_review",
        "summary": interaction["summary"],
        "reasoning": interaction["reasoning"],
        "data": {
            "decision": "requires_strategy_selection",
            "assembly_method": "PCA",
            "gene_id": gene_id,
            "gene_slug": _slugify(gene_id),
            "gene_length": len(sequence),
            "sequence_checksum": _sequence_checksum(sequence),
            "strategy_count": len(strategies),
            "recommended_strategy_id": recommended_strategy_id,
            "recommendation_basis": recommendation_basis,
            "strategies": strategies,
            "evidence_pack": evidence_pack,
            "difficulty_report": difficulty,
            "strategy_comparison": strategy_comparison,
            "evidence_gate": evidence_gate,
            "tool_boundary": tool_boundary,
            "learn_rules": learn_rules,
            "method_boundaries": method_boundaries_ref,
            "review_contract_required": True,
            "review_contract_id": review_binding["contract_id"],
            "review_contract": review_binding,
            "interaction_contract": review_binding,
        },
        "options": [
            {
                "id": f"select_strategy_{strategy['id']}",
                "value": f"select_strategy_{strategy['id']}",
                "label": f"Use {strategy['name']}",
                "variant": (
                    "primary"
                    if recommended_strategy_id
                    and strategy["id"] == recommended_strategy_id
                    else "secondary"
                ),
                "resume_kind": "decision",
                "effect": "approve",
                "selection": {
                    "kind": "assembly_strategy",
                    "strategy_id": strategy["id"],
                },
            }
            for strategy in strategies
        ],
        "review_contract_required": True,
        "review_contract_id": review_binding["contract_id"],
        "review_contract": review_binding,
        "error": None,
    }

    if args.output:
        os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
        output_dir = os.path.abspath(os.path.dirname(args.output) or ".")
        review_path = os.path.abspath(args.output)
        evidence_pack_path = os.path.join(output_dir, "evidence_pack.json")
        difficulty_path = os.path.join(output_dir, "difficulty_report.json")
        comparison_path = os.path.join(output_dir, "strategy_comparison.json")
        report_path = os.path.join(output_dir, "strategy_report.md")
        _write_json(evidence_pack_path, evidence_pack)
        _write_json(difficulty_path, difficulty)
        _write_json(comparison_path, strategy_comparison)
        with open(report_path, "w", encoding="utf-8") as fh:
            fh.write(strategy_report)
        output_files["strategy_review_json"] = review_path
        output_files["evidence_pack_json"] = evidence_pack_path
        output_files["difficulty_report_json"] = difficulty_path
        output_files["strategy_comparison_json"] = comparison_path
        output_files["strategy_report_md"] = report_path
        payload["data"]["output_files"] = output_files
        payload["output_files"] = output_files
        _write_json(review_path, payload)

        output_artifacts = [
            _file_artifact(
                review_path,
                role="assembly_strategy_review_payload",
                schema_version="assembly_strategy_review.v2",
            ),
            _file_artifact(
                comparison_path,
                role="split_strategy_comparison_json",
                schema_version="assembly_strategy_comparison.v1",
            ),
            _file_artifact(
                evidence_pack_path,
                role="evidence_pack_json",
                schema_version="evidence_pack.v1",
            ),
            _file_artifact(
                difficulty_path,
                role="difficulty_report_json",
                schema_version="difficulty_report.v1",
            ),
            _file_artifact(
                report_path,
                role="strategy_report_md",
                schema_version="assembly_strategy_report.v1",
            ),
        ]
        review_data = {
            **payload["data"],
            "validation_status": "pass",
            "output_artifacts": output_artifacts,
        }
        payload["validation_status"] = "pass"
        payload["output_artifacts"] = output_artifacts
        payload["next_review"] = {
            "tool": "request_expert_review",
            "review_type": interaction["review_type"],
            "summary": interaction["summary"],
            "reasoning": interaction["reasoning"],
            "data": review_data,
            "options": payload["options"],
            "review_contract_required": True,
            "review_contract_id": review_binding["contract_id"],
            "review_contract": review_binding,
        }

    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
