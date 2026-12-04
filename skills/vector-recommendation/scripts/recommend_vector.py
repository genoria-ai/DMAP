#!/usr/bin/env python3
"""Recommend reviewable expression vectors from a target-independent catalog."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any


CATALOG_SCHEMA = "vector_recommendation_catalog.v1"
OUTPUT_SCHEMA = "vector_recommendation.v1"
REVIEW_SCHEMA = "vector_recommendation_review.v1"
DEFAULT_CATALOG = (
    Path(__file__).resolve().parents[1]
    / "catalogs"
    / "e_coli_protein_expression_vectors.v1.json"
)
SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SUPPORTED_PROVIDER = "snapgene_official_plasmid_resource"
SUPPORTED_HOST = "www.snapgene.com"
MAX_PROVIDER_FILE_BYTES = 16 * 1024 * 1024
# The no-compatible-vector outcome is a user input boundary.  Reuse the
# canonical exact-vector source interaction so the runtime can materialize a
# hash-bound identity/upload card instead of cascading into resolver errors.
_REPO_ROOT = Path(__file__).resolve().parents[3]
_VECTOR_SOURCE_INTERACTION = (
    _REPO_ROOT
    / "skills"
    / "vector-sequence-resolution"
    / "contracts"
    / "vector_source_input.v1.json"
)
CATALOG_KEYS = {
    "schema_version",
    "catalog_version",
    "catalog_id",
    "description",
    "scope",
    "ranking_policy",
    "records",
}
SCOPE_KEYS = {
    "use_cases",
    "expression_hosts",
    "vector_classes",
    "target_specific_mappings",
}
RANKING_POLICY_KEYS = {
    "method",
    "catalog_priority_direction",
    "selection_policy",
}
RECORD_KEYS = {
    "id",
    "junction_profile_id",
    "name",
    "aliases",
    "vector_class",
    "expression_hosts",
    "promoter_systems",
    "selection_antibiotics",
    "available_n_terminal_tags",
    "available_c_terminal_tags",
    "catalog_priority",
    "automation_ready",
    "automation_blockers",
    "recommendation_summary",
    "tradeoffs",
    "sequence_provider",
}
PROVIDER_KEYS = {
    "provider",
    "provider_record_id",
    "set_id",
    "plasmid_id",
    "expected_name",
    "expected_author",
    "expected_filename",
    "detail_page_url",
    "download_url",
    "expected_download_bytes",
    "expected_file_sha256",
    "expected_sequence_length_bp",
    "expected_topology",
    "expected_sequence_sha256",
    "expected_canonical_circular_sha256",
    "attribution",
}
ATTRIBUTION_KEYS = {
    "collection_page_url",
    "terms_url",
    "required_source_citation",
    "academic_use_note",
    "commercial_use_note",
    "scope_note",
    "evidence_checked_on",
}


class CatalogError(ValueError):
    """The configured catalog cannot support a deterministic recommendation."""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _payload_sha256(payload: dict[str, Any]) -> str:
    stable = {
        key: value
        for key, value in payload.items()
        if key not in {"artifact", "output_artifacts"}
    }
    canonical = json.dumps(
        stable,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _exact_vector_source_interaction_binding() -> dict[str, str]:
    """Return the installed, hash-bound exact-vector input interaction."""

    digest = "sha256:" + hashlib.sha256(
        _VECTOR_SOURCE_INTERACTION.read_bytes()
    ).hexdigest()
    return {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": "vector-sequence-resolution.vector-source-input.v1",
        "interaction_id": "exact_vector_source",
        "owner_skill": "vector-sequence-resolution",
        "path": "skills/vector-sequence-resolution/contracts/vector_source_input.v1.json",
        "sha256": digest,
    }


def _atomic_write(path: Path, content: str) -> None:
    resolved = path.expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{resolved.name}.", suffix=".tmp", dir=str(resolved.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, resolved)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _normal_token(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().casefold()).strip(
        "_"
    )


def _normal_name(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _normal_host(value: Any) -> str:
    normalized = _normal_token(value)
    return {
        "ecoli": "e_coli",
        "escherichia_coli": "e_coli",
    }.get(normalized, normalized)


def _required_text(record: dict[str, Any], key: str) -> str:
    value = str(record.get(key) or "").strip()
    if not value:
        raise CatalogError(f"Catalog record is missing {key}")
    return value


def _required_string_list(record: dict[str, Any], key: str) -> list[str]:
    value = record.get(key)
    if not isinstance(value, list) or not value or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise CatalogError(f"Catalog record {record.get('id') or '<unknown>'} has invalid {key}")
    return [str(item).strip() for item in value]


def _string_list(
    record: dict[str, Any],
    key: str,
    *,
    allow_empty: bool,
) -> list[str]:
    value = record.get(key)
    if not isinstance(value, list) or (not allow_empty and not value) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise CatalogError(
            f"Catalog record {record.get('id') or '<unknown>'} has invalid {key}"
        )
    return [str(item).strip() for item in value]


def _reject_unknown_keys(
    value: dict[str, Any],
    allowed: set[str],
    *,
    label: str,
) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise CatalogError(f"{label} contains unsupported fields: {', '.join(unknown)}")


def _snapgene_url_matches_provider(
    url: str,
    *,
    request_kind: str,
    provider: dict[str, Any],
) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        port = parsed.port
    except (TypeError, ValueError):
        return False
    if (
        parsed.scheme != "https"
        or parsed.hostname != SUPPORTED_HOST
        or port not in {None, 443}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return False
    path = urllib.parse.unquote(parsed.path)
    if (
        "\\" in path
        or "%" in path
        or ".." in path.split("/")
        or any(ord(character) < 32 or ord(character) == 127 for character in path)
    ):
        return False
    set_id = str(provider.get("set_id") or "")
    plasmid_id = urllib.parse.unquote(str(provider.get("plasmid_id") or ""))
    if (
        not set_id
        or not plasmid_id
        or any(
            marker in value
            for value in (set_id, plasmid_id)
            for marker in ("/", "\\", "%")
        )
        or set_id in {".", ".."}
        or plasmid_id in {".", ".."}
        or any(
            ord(character) < 32 or ord(character) == 127
            for character in set_id + plasmid_id
        )
    ):
        return False
    if request_kind == "detail":
        return not parsed.query and path == f"/plasmids/{set_id}/{plasmid_id}"
    if request_kind != "download" or path != "/local/fetch.php":
        return False
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    return query == {"set": [set_id], "plasmid": [plasmid_id]}


def _official_https_url(value: Any) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(value or ""))
        port = parsed.port
    except (TypeError, ValueError):
        return False
    return (
        parsed.scheme == "https"
        and parsed.hostname == SUPPORTED_HOST
        and port in {None, 443}
        and parsed.username is None
        and parsed.password is None
        and not parsed.fragment
    )


def _validate_provider(record: dict[str, Any]) -> None:
    provider = record.get("sequence_provider")
    if not isinstance(provider, dict):
        raise CatalogError(f"Catalog record {record['id']} is missing sequence_provider")
    _reject_unknown_keys(
        provider,
        PROVIDER_KEYS,
        label=f"Catalog record {record['id']} sequence_provider",
    )
    if provider.get("provider") != SUPPORTED_PROVIDER:
        raise CatalogError(
            f"Catalog record {record['id']} has an unsupported sequence provider"
        )
    for key in (
        "provider",
        "provider_record_id",
        "set_id",
        "plasmid_id",
        "expected_name",
        "expected_author",
        "expected_filename",
        "detail_page_url",
        "download_url",
        "expected_topology",
    ):
        _required_text(provider, key)
    for key in (
        "expected_download_bytes",
        "expected_sequence_length_bp",
    ):
        value = provider.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value <= 0
            or value > MAX_PROVIDER_FILE_BYTES
        ):
            raise CatalogError(f"Catalog record {record['id']} has invalid {key}")
    for key in (
        "expected_file_sha256",
        "expected_sequence_sha256",
        "expected_canonical_circular_sha256",
    ):
        if not SHA256_RE.fullmatch(str(provider.get(key) or "")):
            raise CatalogError(f"Catalog record {record['id']} has invalid {key}")
    if provider["expected_name"] != record["name"]:
        raise CatalogError(
            f"Catalog record {record['id']} provider name does not match the vector name"
        )
    if provider["expected_topology"] != "circular":
        raise CatalogError(
            f"Catalog record {record['id']} provider topology must be circular"
        )
    if not _snapgene_url_matches_provider(
        provider["detail_page_url"],
        request_kind="detail",
        provider=provider,
    ) or not _snapgene_url_matches_provider(
        provider["download_url"],
        request_kind="download",
        provider=provider,
    ):
        raise CatalogError(
            f"Catalog record {record['id']} has an invalid provider URL binding"
        )
    attribution = provider.get("attribution")
    if not isinstance(attribution, dict):
        raise CatalogError(f"Catalog record {record['id']} is missing attribution")
    _reject_unknown_keys(
        attribution,
        ATTRIBUTION_KEYS,
        label=f"Catalog record {record['id']} attribution",
    )
    for key in (
        "collection_page_url",
        "terms_url",
        "required_source_citation",
        "academic_use_note",
        "commercial_use_note",
        "scope_note",
        "evidence_checked_on",
    ):
        _required_text(attribution, key)
    if not _official_https_url(attribution["collection_page_url"]):
        raise CatalogError(
            f"Catalog record {record['id']} has an invalid attribution URL"
        )
    if not _official_https_url(attribution["terms_url"]):
        raise CatalogError(
            f"Catalog record {record['id']} has an invalid terms URL"
        )


def load_catalog(path: Path) -> tuple[dict[str, Any], str]:
    resolved = path.expanduser().resolve()
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CatalogError(f"Invalid vector recommendation catalog: {resolved}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != CATALOG_SCHEMA:
        raise CatalogError(f"Catalog schema_version must be {CATALOG_SCHEMA}")
    _reject_unknown_keys(payload, CATALOG_KEYS, label="Catalog")
    _required_text(payload, "catalog_version")
    _required_text(payload, "catalog_id")
    scope = payload.get("scope")
    if not isinstance(scope, dict) or scope.get("target_specific_mappings") is not False:
        raise CatalogError("Catalog must explicitly disable target-specific mappings")
    _reject_unknown_keys(scope, SCOPE_KEYS, label="Catalog scope")
    ranking_policy = payload.get("ranking_policy")
    if not isinstance(ranking_policy, dict):
        raise CatalogError("Catalog ranking_policy must be an object")
    _reject_unknown_keys(
        ranking_policy,
        RANKING_POLICY_KEYS,
        label="Catalog ranking_policy",
    )
    if ranking_policy != {
        "method": "hard_filter_then_catalog_priority",
        "catalog_priority_direction": "ascending",
        "selection_policy": (
            "auto_select_unique_automation_ready_strict_leader_without_"
            "user_tradeoffs_else_review"
        ),
    }:
        raise CatalogError("Catalog ranking_policy is unsupported")
    if scope.get("use_cases") != ["protein_expression"]:
        raise CatalogError("Catalog scope.use_cases must be ['protein_expression']")
    scope_hosts = {_normal_host(item) for item in _required_string_list(scope, "expression_hosts")}
    scope_classes = set(_required_string_list(scope, "vector_classes"))
    if "protein_expression" not in scope_classes:
        raise CatalogError("Catalog scope must include the protein_expression vector class")
    records = payload.get("records")
    if not isinstance(records, list) or not records:
        raise CatalogError("Catalog records must be a non-empty array")

    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            raise CatalogError("Every catalog record must be an object")
        _reject_unknown_keys(record, RECORD_KEYS, label="Catalog record")
        record_id = _required_text(record, "id")
        _required_text(record, "junction_profile_id")
        name = _required_text(record, "name")
        if record_id in seen_ids:
            raise CatalogError(f"Duplicate catalog record id: {record_id}")
        seen_ids.add(record_id)
        aliases = _required_string_list(record, "aliases")
        for identity in [name, *aliases]:
            normalized = _normal_name(identity)
            if normalized in seen_names:
                raise CatalogError(f"Duplicate vector name or alias: {identity}")
            seen_names.add(normalized)
        for key in (
            "expression_hosts",
            "promoter_systems",
            "selection_antibiotics",
            "available_n_terminal_tags",
            "available_c_terminal_tags",
            "tradeoffs",
        ):
            _required_string_list(record, key)
        vector_class = _required_text(record, "vector_class")
        if vector_class != "protein_expression" or vector_class not in scope_classes:
            raise CatalogError(
                f"Catalog record {record_id} is outside the protein-expression scope"
            )
        if not {_normal_host(item) for item in record["expression_hosts"]}.issubset(
            scope_hosts
        ):
            raise CatalogError(
                f"Catalog record {record_id} declares a host outside the catalog scope"
            )
        _required_text(record, "recommendation_summary")
        priority = record.get("catalog_priority")
        if isinstance(priority, bool) or not isinstance(priority, int) or priority < 0:
            raise CatalogError(f"Catalog record {record_id} has invalid catalog_priority")
        automation_ready = record.get("automation_ready")
        if not isinstance(automation_ready, bool):
            raise CatalogError(f"Catalog record {record_id} has invalid automation_ready")
        blockers = _string_list(record, "automation_blockers", allow_empty=True)
        if automation_ready and blockers:
            raise CatalogError(
                f"Catalog record {record_id} cannot be automation-ready with blockers"
            )
        if not automation_ready and not blockers:
            raise CatalogError(
                f"Catalog record {record_id} must explain why automation is unavailable"
            )
        _validate_provider(record)
    return payload, _sha256_file(resolved)


def _record_names(record: dict[str, Any]) -> list[str]:
    return [str(record["name"]), *[str(item) for item in record["aliases"]]]


def _candidate(
    record: dict[str, Any],
    *,
    expression_host: str,
    requested_vector: str,
    promoter_system: str,
    selection_antibiotic: str,
    required_n_terminal_tag: str,
    required_c_terminal_tag: str,
) -> dict[str, Any]:
    exclusions: list[str] = []
    matched: list[str] = []

    hosts = {_normal_host(item) for item in record["expression_hosts"]}
    if expression_host not in hosts:
        exclusions.append("expression_host_not_supported")
    else:
        matched.append(f"expression_host={expression_host}")

    if requested_vector:
        requested = _normal_name(requested_vector)
        if requested not in {_normal_name(item) for item in _record_names(record)}:
            exclusions.append("requested_vector_not_exact_catalog_name_or_alias")
        else:
            matched.append(f"requested_vector={requested_vector}")

    filters = (
        ("promoter_system", promoter_system, record["promoter_systems"]),
        ("selection_antibiotic", selection_antibiotic, record["selection_antibiotics"]),
        (
            "required_n_terminal_tag",
            required_n_terminal_tag,
            record["available_n_terminal_tags"],
        ),
        (
            "required_c_terminal_tag",
            required_c_terminal_tag,
            record["available_c_terminal_tags"],
        ),
    )
    for label, requested, available in filters:
        if not requested:
            continue
        if requested not in {_normal_token(item) for item in available}:
            exclusions.append(f"{label}_not_supported")
        else:
            matched.append(f"{label}={requested}")

    provider = record["sequence_provider"]
    eligible = not exclusions
    score = (10_000 - int(record["catalog_priority"])) if eligible else 0
    score += 100 * max(0, len(matched) - 1) if eligible else 0
    return {
        "candidate_id": record["id"],
        "junction_profile_id": record["junction_profile_id"],
        "name": record["name"],
        "aliases": list(record["aliases"]),
        "eligible": eligible,
        "automation_ready": bool(record["automation_ready"]),
        "automation_blockers": list(record["automation_blockers"]),
        "auto_selection_eligible": False,
        "exclusion_reasons": exclusions,
        "score": score,
        "matched_requirements": matched,
        "capabilities": {
            "expression_hosts": list(record["expression_hosts"]),
            "vector_class": record["vector_class"],
            "promoter_systems": list(record["promoter_systems"]),
            "selection_antibiotics": list(record["selection_antibiotics"]),
            "available_n_terminal_tags": list(record["available_n_terminal_tags"]),
            "available_c_terminal_tags": list(record["available_c_terminal_tags"]),
        },
        "summary": record["recommendation_summary"],
        "tradeoffs": list(record["tradeoffs"]),
        "sequence_resolution_handoff": {
            "requested_vector": record["name"],
            "provider_catalog_record_id": record["id"],
            "junction_profile_id": record["junction_profile_id"],
            "expected_file_sha256": provider["expected_file_sha256"],
            "expected_sequence_sha256": provider["expected_sequence_sha256"],
            "expected_canonical_circular_sha256": provider[
                "expected_canonical_circular_sha256"
            ],
        },
    }


def recommend(
    *,
    catalog: dict[str, Any],
    catalog_path: Path,
    catalog_sha256: str,
    use_case: str,
    expression_host: str,
    selected_candidate_id: str = "",
    requested_vector: str = "",
    promoter_system: str = "",
    selection_antibiotic: str = "",
    required_n_terminal_tag: str = "",
    required_c_terminal_tag: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    normalized_use_case = _normal_token(use_case)
    if normalized_use_case != "protein_expression":
        raise ValueError("use_case must be protein_expression")
    query = {
        "use_case": normalized_use_case,
        "expression_host": _normal_host(expression_host),
        "requested_vector": str(requested_vector or "").strip() or None,
        "promoter_system": _normal_token(promoter_system) or None,
        "selection_antibiotic": _normal_token(selection_antibiotic) or None,
        "required_n_terminal_tag": _normal_token(required_n_terminal_tag) or None,
        "required_c_terminal_tag": _normal_token(required_c_terminal_tag) or None,
    }
    if not query["expression_host"]:
        raise ValueError("expression_host is required")

    candidates = [
        _candidate(
            record,
            expression_host=str(query["expression_host"]),
            requested_vector=str(query["requested_vector"] or ""),
            promoter_system=str(query["promoter_system"] or ""),
            selection_antibiotic=str(query["selection_antibiotic"] or ""),
            required_n_terminal_tag=str(query["required_n_terminal_tag"] or ""),
            required_c_terminal_tag=str(query["required_c_terminal_tag"] or ""),
        )
        for record in catalog["records"]
    ]
    candidates.sort(
        key=lambda item: (
            0 if item["eligible"] else 1,
            -int(item["score"]),
            str(item["candidate_id"]),
        )
    )
    eligible = [candidate for candidate in candidates if candidate["eligible"]]
    recommended = eligible[0] if eligible else None
    user_tradeoffs = [
        key
        for key in (
            "promoter_system",
            "selection_antibiotic",
            "required_n_terminal_tag",
            "required_c_terminal_tag",
        )
        if query[key]
    ]
    automation_ready = [
        candidate for candidate in eligible if candidate["automation_ready"]
    ]
    unique_ready_leads = (
        len(automation_ready) == 1
        and recommended is not None
        and automation_ready[0]["candidate_id"] == recommended["candidate_id"]
        and (
            len(eligible) == 1
            or int(automation_ready[0]["score"]) > int(eligible[1]["score"])
        )
    )

    selected: dict[str, Any] | None = None
    selection_mode = "no_compatible_vector"
    auto_selection_eligible = False
    explicit_candidate_id = str(selected_candidate_id or "").strip()
    if explicit_candidate_id:
        selected = next(
            (
                candidate
                for candidate in eligible
                if candidate["candidate_id"] == explicit_candidate_id
            ),
            None,
        )
        if selected is None:
            raise ValueError(
                "selected_candidate_id must identify an eligible catalog candidate"
            )
        selection_mode = "explicit_catalog_selection"
    elif query["requested_vector"] and len(eligible) == 1:
        selected = eligible[0]
        selection_mode = "explicit_requested_vector"
    elif unique_ready_leads and not user_tradeoffs:
        selected = automation_ready[0]
        selected["auto_selection_eligible"] = True
        selection_mode = "auto_selected_unique_automation_ready"
        auto_selection_eligible = True
    elif eligible:
        selection_mode = "review_required"

    catalog_ref = {
        "path": str(catalog_path.expanduser().resolve()),
        "sha256": catalog_sha256,
        "catalog_id": catalog["catalog_id"],
        "catalog_version": catalog["catalog_version"],
    }
    for candidate in candidates:
        candidate_handoff = candidate["sequence_resolution_handoff"]
        candidate_handoff["official_provider_catalog"] = catalog_ref["path"]
        candidate_handoff["expected_provider_catalog_sha256"] = catalog_ref["sha256"]
    handoff = None
    if selected is not None:
        handoff = dict(selected["sequence_resolution_handoff"])
        handoff["resolver_arguments"] = {
            "requested_vector": handoff["requested_vector"],
            "provider_catalog_record_id": handoff["provider_catalog_record_id"],
            "expected_provider_catalog_sha256": catalog_ref["sha256"],
            "expected_file_sha256": handoff["expected_file_sha256"],
            "expected_sequence_sha256": handoff["expected_sequence_sha256"],
            "expected_canonical_circular_sha256": handoff[
                "expected_canonical_circular_sha256"
            ],
            "expected_junction_profile_id": handoff["junction_profile_id"],
            "official_provider_catalog": catalog_ref["path"],
        }
    status = (
        "ready_for_resolution"
        if selected is not None and selected["automation_ready"]
        else "selected_with_automation_blockers"
        if selected is not None
        else "requires_review"
        if eligible
        else "no_compatible_vector"
    )
    selection_required = bool(eligible and selected is None)
    if selection_mode == "auto_selected_unique_automation_ready":
        recommendation_reason = (
            "The only automation-ready compatible record has a strictly higher "
            "deterministic rank. Its assumptions remain reviewable in the combined "
            "vector-frame review."
        )
    elif recommended:
        recommendation_reason = (
            "Highest-ranked compatible record under the catalog's declared, "
            "target-independent priority."
        )
    else:
        recommendation_reason = None
    result = {
        "schema_version": OUTPUT_SCHEMA,
        "status": status,
        "query": query,
        "catalog": catalog_ref,
        "selection_mode": selection_mode,
        "selection_required": selection_required,
        "auto_selection_eligible": auto_selection_eligible,
        "user_specified_tradeoffs": user_tradeoffs,
        "decision_owner": (
            "user"
            if selection_required or selection_mode.startswith("explicit_")
            else "agent"
        ),
        "recommended_candidate_id": (
            recommended["candidate_id"] if recommended else None
        ),
        "selected_candidate_id": selected["candidate_id"] if selected else None,
        "selected_candidate": selected,
        "automation_ready": bool(selected and selected["automation_ready"]),
        "automation_blockers": (
            list(selected["automation_blockers"]) if selected else []
        ),
        "sequence_resolution_handoff": handoff,
        "recommendation_reason": recommendation_reason,
        "candidates": candidates,
    }
    if status == "no_compatible_vector":
        result.update(
            {
                # The installed catalog is an acceleration index, not the
                # product's vector whitelist.  A miss transfers ownership to
                # the Agent so it can invoke the exact public resolver before
                # asking the user for a private source.
                "decision_owner": "agent",
                "retryable": True,
                "fallback_allowed": False,
                "agent_discovery_required": True,
                "next_action": "resolve_exact_vector_sequence",
                "resolution_state": "agent_discovery_required",
                "executor_instruction": (
                    "Catalog coverage was insufficient. Continue with exact "
                    "public vector discovery using vector-sequence-resolution; "
                    "do not request upload or exact-source input until a complete "
                    "vector_source_exhaustion receipt exists."
                ),
            }
        )
    review = {
        "schema_version": REVIEW_SCHEMA,
        "review_type": "planner_clarification",
        "delivery": (
            "planner_clarification" if selection_required else "artifact_only"
        ),
        "runtime_review_compatible": False,
        "decision": "not_required" if selected is not None else result["status"],
        "question": (
            "Which compatible expression vector should be resolved for the construct?"
            if selection_required
            else None
            if selected is not None
            else (
                "No catalog vector satisfies the declared host and vector "
                "requirements. Adjust the requirements or provide an exact "
                "vector source."
            )
        ),
        "selection_mode": selection_mode,
        "selection_required": selection_required,
        "auto_selection_eligible": auto_selection_eligible,
        "allow_other": bool(selection_required or not eligible),
        "recommended_candidate_id": result["recommended_candidate_id"],
        "recommendation_reason": result["recommendation_reason"],
        "selected_candidate_id": result["selected_candidate_id"],
        "selected_candidate": selected,
        "automation_ready": result["automation_ready"],
        "automation_blockers": result["automation_blockers"],
        "sequence_resolution_handoff": handoff,
        "catalog": catalog_ref,
        "query": query,
        "candidates": candidates,
        "options": [
            {
                "id": candidate["candidate_id"],
                "value": candidate["candidate_id"],
                "label": candidate["name"],
                "description": candidate["summary"],
            }
            for candidate in eligible
            if selection_required
        ],
        "actions": (
            []
            if eligible
            else [
                {
                    "id": "adjust_vector_requirements",
                    "label": "Adjust expression-vector requirements",
                },
                {
                    "id": "provide_exact_vector_source",
                    "label": "Provide an exact vector name, accession, or file",
                },
            ]
        ),
    }
    if status == "no_compatible_vector":
        review.update(
            {
                # Preserve this as an artifact-only handoff.  The runtime must
                # not materialize the terminal input card from the recommender
                # result; the resolver owns the next public discovery action.
                "review_type": "agent_discovery",
                "delivery": "artifact_only",
                "decision_owner": "agent",
                "retryable": True,
                "fallback_allowed": False,
                "agent_discovery_required": True,
                "resolution_state": "agent_discovery_required",
                "next_action": "resolve_exact_vector_sequence",
                "executor_instruction": result["executor_instruction"],
                "missing_fields": [],
                "options": [],
            }
        )
    return result, review


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--use-case",
        required=True,
        choices=["protein_expression"],
    )
    parser.add_argument("--expression-host", required=True)
    parser.add_argument("--selected-candidate-id", default="")
    parser.add_argument("--requested-vector", default="")
    parser.add_argument("--promoter-system", default="")
    parser.add_argument("--selection-antibiotic", default="")
    parser.add_argument("--required-n-terminal-tag", default="")
    parser.add_argument("--required-c-terminal-tag", default="")
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG))
    parser.add_argument("--output", required=True)
    parser.add_argument("--output-review-payload", required=True)
    return parser


def main() -> int:
    args = _parser().parse_args()
    catalog_path = Path(args.catalog)
    catalog, catalog_sha256 = load_catalog(catalog_path)
    result, review = recommend(
        catalog=catalog,
        catalog_path=catalog_path,
        catalog_sha256=catalog_sha256,
        use_case=args.use_case,
        expression_host=args.expression_host,
        selected_candidate_id=args.selected_candidate_id,
        requested_vector=args.requested_vector,
        promoter_system=args.promoter_system,
        selection_antibiotic=args.selection_antibiotic,
        required_n_terminal_tag=args.required_n_terminal_tag,
        required_c_terminal_tag=args.required_c_terminal_tag,
    )
    output = Path(args.output)
    review_output = Path(args.output_review_payload)
    _write_json(output, result)
    _write_json(review_output, review)
    output_artifacts = [
        {
            "role": "vector_recommendation",
            "path": str(output.expanduser().resolve()),
            "sha256": _sha256_file(output.expanduser().resolve()),
            "payload_sha256": _payload_sha256(result),
            "schema_version": OUTPUT_SCHEMA,
        },
        {
            "role": "vector_recommendation_review_payload",
            "path": str(review_output.expanduser().resolve()),
            "sha256": _sha256_file(review_output.expanduser().resolve()),
            "payload_sha256": _payload_sha256(review),
            "schema_version": REVIEW_SCHEMA,
        },
    ]
    print(
        json.dumps(
            {
                "status": result["status"],
                "selection_mode": result["selection_mode"],
                "selection_required": result["selection_required"],
                "auto_selection_eligible": result["auto_selection_eligible"],
                "automation_ready": result["automation_ready"],
                "automation_blockers": result["automation_blockers"],
                "recommended_candidate_id": result["recommended_candidate_id"],
                "selected_candidate_id": result["selected_candidate_id"],
                # The resolver handoff is intentionally compact and contains
                # hashes/identifiers only, never vector bases. Expose it on
                # stdout so the next executor turn can copy the exact provider
                # arguments without ad-hoc artifact inspection or truncation.
                "sequence_resolution_handoff": result[
                    "sequence_resolution_handoff"
                ],
                "eligible_candidate_count": sum(
                    1 for candidate in result["candidates"] if candidate["eligible"]
                ),
                "output_files": {
                    "recommendation": str(output.expanduser().resolve()),
                    "review_payload": str(review_output.expanduser().resolve()),
                },
                "output_artifacts": output_artifacts,
                **(
                    {
                        "review_type": "vector_input_required",
                        "decision_owner": "user",
                        "retryable": True,
                        "fallback_allowed": True,
                        "resolution_state": "requires_exact_vector_source",
                        "missing_fields": ["exact_vector_sequence_source"],
                        "input_contract_id": "vector-sequence-resolution.vector-source-input.v1",
                        "input_contract": _exact_vector_source_interaction_binding(),
                        "interaction_contract": _exact_vector_source_interaction_binding(),
                    }
                    if result["status"] == "no_compatible_vector"
                    else {}
                ),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
