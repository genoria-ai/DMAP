#!/usr/bin/env python3
"""Build one exact review from three approved DNA sequence identities."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence


CANDIDATES_SCHEMA = "sequence_panel_candidates.v1"
REVIEW_SCHEMA = "sequence_panel_review.v1"
IDENTITY_SCHEMA = "sequence_identity.v3"
INTERACTION_SCHEMA = "skill_interaction_binding.v1"
INTERACTION_OWNER = "gene-assembly-workflow"
INTERACTION_CONTRACT_ID = "gene-assembly-workflow.sequence-panel-selection.v1"
INTERACTION_ID = "candidate_panel_selection"
INTERACTION_RELATIVE_PATH = (
    "skills/gene-assembly-workflow/contracts/sequence_panel_selection.v1.json"
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ACCESSION_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[1-9][0-9]*)?$")
ARTIFACT_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,511}$")


class PanelReviewError(ValueError):
    """Stable, path-free producer failure."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _prefixed_sha256(value: str) -> str:
    return f"sha256:{value}"


def _normalized_sha256(value: Any, *, code: str) -> str:
    digest = str(value or "").strip().lower().removeprefix("sha256:")
    if SHA256_RE.fullmatch(digest) is None:
        raise PanelReviewError(code)
    return digest


def _required_text(value: Any, *, code: str) -> str:
    text = str(value or "").strip()
    if not text or any(character in text for character in "\r\n\x00"):
        raise PanelReviewError(code)
    return text


def _artifact_key(value: Any, *, code: str) -> str:
    key = str(value or "").strip()
    parsed = PurePosixPath(key)
    if (
        ARTIFACT_KEY_RE.fullmatch(key) is None
        or parsed.is_absolute()
        or key.endswith("/")
        or ".." in parsed.parts
        or any(part in {"", "."} for part in parsed.parts)
    ):
        raise PanelReviewError(code)
    return key


def _canonical_json_bytes(value: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def _load_json_object(raw: bytes, *, index: int) -> Mapping[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PanelReviewError(f"source_{index}_json_invalid") from exc
    if not isinstance(value, Mapping):
        raise PanelReviewError(f"source_{index}_identity_not_object")
    return value


def _source_accession(source: Mapping[str, Any], *, index: int) -> str:
    raw_accession = source.get("accession")
    raw_version = source.get("accession_version")
    accession = (
        _required_text(raw_accession, code=f"source_{index}_accession_invalid")
        if raw_accession not in (None, "")
        else ""
    )
    version = (
        _required_text(raw_version, code=f"source_{index}_accession_version_invalid")
        if raw_version not in (None, "")
        else ""
    )
    if not accession or ACCESSION_RE.fullmatch(accession) is None:
        raise PanelReviewError(f"source_{index}_accession_invalid")
    if version:
        if (
            ACCESSION_RE.fullmatch(version) is None
            or (version != accession and not version.startswith(f"{accession}."))
        ):
            raise PanelReviewError(f"source_{index}_accession_version_invalid")
        return version
    return accession


def _approved_identity(
    *,
    index: int,
    path: Path,
    expected_file_sha256: str,
    artifact_key: str,
) -> tuple[dict[str, Any], dict[str, str]]:
    expected = _normalized_sha256(
        expected_file_sha256,
        code=f"source_{index}_expected_sha256_invalid",
    )
    raw = path.read_bytes()
    actual = _sha256_bytes(raw)
    if actual != expected:
        raise PanelReviewError(f"source_{index}_file_sha256_mismatch")

    identity = _load_json_object(raw, index=index)
    if identity.get("schema_version") != IDENTITY_SCHEMA:
        raise PanelReviewError(f"source_{index}_identity_schema_invalid")
    if identity.get("selection_status") != "approved":
        raise PanelReviewError(f"source_{index}_identity_not_approved")
    if identity.get("requires_sequence_confirmation") is not False:
        raise PanelReviewError(f"source_{index}_confirmation_not_closed")

    target = _required_text(
        identity.get("requested_target"),
        code=f"source_{index}_requested_target_invalid",
    )
    selected = identity.get("selected_sequence")
    if not isinstance(selected, Mapping):
        raise PanelReviewError(f"source_{index}_selected_sequence_invalid")
    if selected.get("kind") != "dna":
        raise PanelReviewError(f"source_{index}_selected_sequence_not_dna")
    length = selected.get("length")
    if isinstance(length, bool) or not isinstance(length, int) or length <= 0:
        raise PanelReviewError(f"source_{index}_sequence_length_invalid")
    sequence_sha256 = _normalized_sha256(
        selected.get("sha256"),
        code=f"source_{index}_sequence_sha256_invalid",
    )
    source = identity.get("source")
    if not isinstance(source, Mapping):
        raise PanelReviewError(f"source_{index}_source_invalid")
    accession = _source_accession(source, index=index)
    public_key = _artifact_key(
        artifact_key,
        code=f"source_{index}_artifact_key_invalid",
    )
    file_sha256 = _prefixed_sha256(actual)

    candidate = {
        "candidate_id": f"panel:{index}:{accession.casefold()}",
        "requested_target": target,
        "accession": accession,
        "sequence_length": length,
        "sequence_sha256": sequence_sha256,
        "eligible": True,
        "disqualification_reason": None,
        "source_identity": {
            "artifact_key": public_key,
            "sha256": file_sha256,
        },
    }
    source_identity = {
        "requested_target": target,
        "artifact_key": public_key,
        "sha256": file_sha256,
    }
    return candidate, source_identity


def _require_distinct(rows: Sequence[Mapping[str, Any]], field: str) -> None:
    values = [str(row.get(field) or "").strip().casefold() for row in rows]
    if len(values) != len(set(values)):
        raise PanelReviewError(f"duplicate_{field}")


def _interaction_contract_path() -> Path:
    skills_root = Path(__file__).resolve().parents[2]
    return (
        skills_root
        / INTERACTION_OWNER
        / "contracts"
        / "sequence_panel_selection.v1.json"
    )


def _interaction_binding() -> dict[str, str]:
    raw = _interaction_contract_path().read_bytes()
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PanelReviewError("interaction_contract_json_invalid") from exc
    if (
        not isinstance(manifest, Mapping)
        or manifest.get("schema_version") != "skill_interaction_contract.v1"
        or manifest.get("owner_skill") != INTERACTION_OWNER
        or manifest.get("contract_id") != INTERACTION_CONTRACT_ID
        or not isinstance(manifest.get("interactions"), Mapping)
        or INTERACTION_ID not in manifest["interactions"]
    ):
        raise PanelReviewError("interaction_contract_invalid")
    return {
        "schema_version": INTERACTION_SCHEMA,
        "contract_id": INTERACTION_CONTRACT_ID,
        "interaction_id": INTERACTION_ID,
        "owner_skill": INTERACTION_OWNER,
        "path": INTERACTION_RELATIVE_PATH,
        "sha256": _prefixed_sha256(_sha256_bytes(raw)),
    }


def build_review(
    *,
    source_paths: Sequence[Path],
    expected_source_sha256s: Sequence[str],
    source_artifact_keys: Sequence[str],
    output_candidates_path: Path,
    output_candidates_artifact_key: str,
    output_review_path: Path,
    output_review_artifact_key: str,
) -> dict[str, Any]:
    """Validate three immutable identities and emit the exact panel artifacts."""

    if not (
        len(source_paths)
        == len(expected_source_sha256s)
        == len(source_artifact_keys)
        == 3
    ):
        raise PanelReviewError("source_count_must_equal_three")
    candidates_key = _artifact_key(
        output_candidates_artifact_key,
        code="output_candidates_artifact_key_invalid",
    )
    review_key = _artifact_key(
        output_review_artifact_key,
        code="output_review_artifact_key_invalid",
    )
    if candidates_key == review_key or output_candidates_path == output_review_path:
        raise PanelReviewError("output_artifacts_must_be_distinct")

    candidates: list[dict[str, Any]] = []
    source_identities: list[dict[str, str]] = []
    for index, (path, expected_sha256, artifact_key) in enumerate(
        zip(source_paths, expected_source_sha256s, source_artifact_keys, strict=True),
        start=1,
    ):
        candidate, source_identity = _approved_identity(
            index=index,
            path=path,
            expected_file_sha256=expected_sha256,
            artifact_key=artifact_key,
        )
        candidates.append(candidate)
        source_identities.append(source_identity)

    for field in ("requested_target", "accession", "sequence_sha256"):
        _require_distinct(candidates, field)
    _require_distinct(source_identities, "artifact_key")

    candidates_payload = {
        "schema_version": CANDIDATES_SCHEMA,
        "candidate_count": 3,
        "source_identities": source_identities,
        "candidates": candidates,
    }
    output_candidates_path.parent.mkdir(parents=True, exist_ok=True)
    candidates_bytes = _canonical_json_bytes(candidates_payload)
    output_candidates_path.write_bytes(candidates_bytes)
    candidates_ref = {
        "schema_version": CANDIDATES_SCHEMA,
        "role": "sequence_panel_candidates",
        "artifact_key": candidates_key,
        "sha256": _prefixed_sha256(_sha256_bytes(candidates_bytes)),
    }

    interaction = _interaction_binding()
    review_artifact_payload = {
        "schema_version": REVIEW_SCHEMA,
        "review_type": "sequence_selection",
        "selection_required": True,
        "selection_maximum": 2,
        "source_artifact": candidates_ref,
        "source_identities": source_identities,
        "candidates": candidates,
        "interaction_contract": interaction,
    }
    output_review_path.parent.mkdir(parents=True, exist_ok=True)
    review_bytes = _canonical_json_bytes(review_artifact_payload)
    output_review_path.write_bytes(review_bytes)
    review_ref = {
        "schema_version": REVIEW_SCHEMA,
        "role": "sequence_panel_review",
        "artifact_key": review_key,
        "sha256": _prefixed_sha256(_sha256_bytes(review_bytes)),
    }
    review_data = {
        **review_artifact_payload,
        "review_artifact": review_ref,
        "review_contract_required": True,
        "review_contract_id": INTERACTION_CONTRACT_ID,
        "review_contract": interaction,
    }
    review_payload = {
        "review_type": "sequence_selection",
        "summary": "Three approved DNA identities are ready for panel selection.",
        "reasoning": (
            "Every retained row remains an independent target-specific workflow "
            "bound to its approved identity bytes."
        ),
        "review_contract_required": True,
        "review_contract_id": INTERACTION_CONTRACT_ID,
        "review_contract": interaction,
        "interaction_contract": interaction,
        "data": review_data,
    }
    return {
        "status": "requires_review",
        "review_type": "sequence_selection",
        "selection_required": True,
        "review_payload": review_payload,
        "output_artifacts": [candidates_ref, review_ref],
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    for index in range(1, 4):
        parser.add_argument(f"--source-{index}", required=True, type=Path)
        parser.add_argument(f"--expected-source-{index}-sha256", required=True)
        parser.add_argument(f"--source-{index}-artifact-key", required=True)
    parser.add_argument("--output-candidates", required=True, type=Path)
    parser.add_argument("--output-candidates-artifact-key", required=True)
    parser.add_argument("--output-review", required=True, type=Path)
    parser.add_argument("--output-review-artifact-key", required=True)
    return parser


def _error_payload(code: str) -> str:
    return json.dumps(
        {
            "status": "error",
            "error_type": "sequence_panel_review_contract_error",
            "error_code": code,
            "error": code,
            "retryable": False,
            "fallback_allowed": False,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def main() -> int:
    args = _parser().parse_args()
    try:
        result = build_review(
            source_paths=[args.source_1, args.source_2, args.source_3],
            expected_source_sha256s=[
                args.expected_source_1_sha256,
                args.expected_source_2_sha256,
                args.expected_source_3_sha256,
            ],
            source_artifact_keys=[
                args.source_1_artifact_key,
                args.source_2_artifact_key,
                args.source_3_artifact_key,
            ],
            output_candidates_path=args.output_candidates,
            output_candidates_artifact_key=args.output_candidates_artifact_key,
            output_review_path=args.output_review,
            output_review_artifact_key=args.output_review_artifact_key,
        )
    except PanelReviewError as exc:
        print(_error_payload(exc.code))
        return 2
    except OSError:
        print(_error_payload("artifact_io_error"))
        return 2
    except (TypeError, ValueError):
        print(_error_payload("producer_contract_error"))
        return 2
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
