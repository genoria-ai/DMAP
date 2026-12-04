"""Canonical source/build fingerprint shared by release-aware services.

The fingerprint is generated once after the production frontend build and is
then copied byte-for-byte into the public frontend, API image, and worker image.
The sandbox image carries the same release ID plus its own source digest as
immutable OCI labels. Runtime code only reads and validates the generated file;
it never invents a fallback release identity.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Mapping


RELEASE_FINGERPRINT_SCHEMA = "aio_dna_release_fingerprint.v1"
DEFAULT_CONTAINER_FINGERPRINT = Path("/app/release-fingerprint.json")
DEFAULT_LOCAL_FINGERPRINT = (
    Path(__file__).resolve().parents[1] / ".release" / "release-fingerprint.json"
)


class ReleaseFingerprintError(RuntimeError):
    """A generated release fingerprint is absent or internally inconsistent."""


def canonical_json_bytes(value: Any) -> bytes:
    """Encode one value using the release fingerprint's stable JSON form."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sha256_bytes(value: bytes) -> str:
    """Return a normalized SHA-256 identifier."""

    return "sha256:" + hashlib.sha256(value).hexdigest()


def release_identity_material(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return the exact immutable fields covered by ``release_id``."""

    return {
        "schema_version": payload.get("schema_version"),
        "components": payload.get("components"),
    }


def compute_release_id(payload: Mapping[str, Any]) -> str:
    """Compute the release ID from canonical component evidence."""

    return sha256_bytes(canonical_json_bytes(release_identity_material(payload)))


def validate_release_fingerprint(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and return a defensive copy of one generated fingerprint."""

    if payload.get("schema_version") != RELEASE_FINGERPRINT_SCHEMA:
        raise ReleaseFingerprintError("unsupported release fingerprint schema")
    components = payload.get("components")
    if not isinstance(components, Mapping) or not components:
        raise ReleaseFingerprintError("release fingerprint has no components")
    required = {
        "frontend_assets",
        "api_source",
        "worker_source",
        "contracts_skills",
        "sandbox_source",
    }
    missing = sorted(required - set(str(key) for key in components))
    if missing:
        raise ReleaseFingerprintError(
            "release fingerprint is missing components: " + ", ".join(missing)
        )
    for name in sorted(required):
        component = components.get(name)
        if not isinstance(component, Mapping):
            raise ReleaseFingerprintError(
                f"release fingerprint component {name!r} is invalid"
            )
        digest = str(component.get("sha256") or "")
        if len(digest) != 71 or not digest.startswith("sha256:"):
            raise ReleaseFingerprintError(
                f"release fingerprint component {name!r} has no SHA-256"
            )
        try:
            int(digest.removeprefix("sha256:"), 16)
        except ValueError as exc:
            raise ReleaseFingerprintError(
                f"release fingerprint component {name!r} has invalid SHA-256"
            ) from exc
        if int(component.get("file_count") or 0) <= 0:
            raise ReleaseFingerprintError(
                f"release fingerprint component {name!r} selected no files"
            )
    expected = compute_release_id(payload)
    actual = str(payload.get("release_id") or "")
    if actual != expected:
        raise ReleaseFingerprintError("release fingerprint ID does not match its bytes")
    return json.loads(json.dumps(dict(payload), ensure_ascii=False))


def configured_fingerprint_path() -> Path:
    """Resolve the runtime fingerprint without exposing its path publicly."""

    configured = os.getenv("AIO_RELEASE_FINGERPRINT_PATH", "").strip()
    if configured:
        return Path(configured)
    if DEFAULT_CONTAINER_FINGERPRINT.is_file():
        return DEFAULT_CONTAINER_FINGERPRINT
    return DEFAULT_LOCAL_FINGERPRINT


def load_release_fingerprint(path: Path | None = None) -> dict[str, Any]:
    """Load and strictly validate the generated fingerprint file."""

    source = (path or configured_fingerprint_path()).expanduser().resolve()
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ReleaseFingerprintError("release fingerprint file is absent") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ReleaseFingerprintError("release fingerprint file is unreadable") from exc
    if not isinstance(payload, Mapping):
        raise ReleaseFingerprintError("release fingerprint root must be an object")
    return validate_release_fingerprint(payload)


def public_release_fingerprint(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return the non-secret projection served by API and frontend builds."""

    validated = validate_release_fingerprint(payload)
    return {
        "schema_version": validated["schema_version"],
        "release_id": validated["release_id"],
        "generated_at": validated.get("generated_at"),
        "components": validated["components"],
    }


def fingerprint_document_sha256(payload: Mapping[str, Any]) -> str:
    """Hash the complete public fingerprint document, including build time."""

    return sha256_bytes(canonical_json_bytes(public_release_fingerprint(payload)))


def public_run_attestation(value: Any) -> dict[str, Any] | None:
    """Project persisted run evidence without worker/container internals."""

    if not isinstance(value, Mapping):
        return None
    allowed = {
        "schema_version",
        "status",
        "segment",
        "release_id",
        "fingerprint_sha256",
        "worker_source_sha256",
        "sandbox",
    }

    def public_segment(segment: Mapping[str, Any]) -> dict[str, Any]:
        projected = {key: segment[key] for key in allowed if key in segment}
        sandbox = projected.get("sandbox")
        if isinstance(sandbox, Mapping):
            projected["sandbox"] = {
                key: sandbox[key]
                for key in ("image_id", "release_id", "source_sha256", "profile")
                if key in sandbox
            }
        return projected

    result = public_segment(value)
    segments = value.get("segments")
    if isinstance(segments, list):
        result["segments"] = [
            public_segment(item)
            for item in segments
            if isinstance(item, Mapping)
        ]
    return result
