"""Persisted evidence binding each run segment to one built release."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

import docker

from agent_worker.sandbox.aio_sandbox_manager import (
    SANDBOX_IMAGE,
    SANDBOX_RUNTIME_PROFILE,
)
from infra.release_fingerprint import (
    ReleaseFingerprintError,
    fingerprint_document_sha256,
    load_release_fingerprint,
)


SANDBOX_RELEASE_ID_LABEL = "org.aio-dna.release-id"
SANDBOX_SOURCE_SHA256_LABEL = "org.aio-dna.sandbox-source-sha256"

_attestation_lock = asyncio.Lock()
_attestation_base: dict[str, Any] | None = None


def _collect_attestation_base() -> dict[str, Any]:
    try:
        fingerprint = load_release_fingerprint()
    except ReleaseFingerprintError:
        return {
            "status": "unavailable",
            "release_id": None,
            "fingerprint_sha256": None,
            "worker_source_sha256": None,
            "sandbox": {
                "image_id": None,
                "release_id": None,
                "source_sha256": None,
                "profile": SANDBOX_RUNTIME_PROFILE,
            },
        }

    release_id = str(fingerprint["release_id"])
    expected_sandbox_source = str(
        fingerprint["components"]["sandbox_source"]["sha256"]
    )
    sandbox: dict[str, Any] = {
        "image_id": None,
        "release_id": None,
        "source_sha256": None,
        "profile": SANDBOX_RUNTIME_PROFILE,
    }
    try:
        client = docker.from_env()
        try:
            image = client.images.get(SANDBOX_IMAGE)
            attrs = image.attrs if isinstance(image.attrs, dict) else {}
            config = attrs.get("Config") if isinstance(attrs.get("Config"), dict) else {}
            labels = config.get("Labels") if isinstance(config.get("Labels"), dict) else {}
            sandbox.update(
                {
                    "image_id": attrs.get("Id") or getattr(image, "id", None),
                    "release_id": labels.get(SANDBOX_RELEASE_ID_LABEL),
                    "source_sha256": labels.get(SANDBOX_SOURCE_SHA256_LABEL),
                }
            )
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()
    except Exception:
        pass

    verified = (
        sandbox.get("image_id")
        and sandbox.get("release_id") == release_id
        and sandbox.get("source_sha256") == expected_sandbox_source
    )
    return {
        "status": "verified" if verified else "mismatch",
        "release_id": release_id,
        "fingerprint_sha256": fingerprint_document_sha256(fingerprint),
        "worker_source_sha256": fingerprint["components"]["worker_source"][
            "sha256"
        ],
        "sandbox": sandbox,
    }


async def get_run_release_attestation(
    *,
    worker_id: str,
    is_resume: bool,
    execution_segment_id: UUID | str | None = None,
) -> dict[str, Any]:
    """Return one safe attestation record for a fresh or resumed segment."""

    global _attestation_base
    if _attestation_base is None:
        async with _attestation_lock:
            if _attestation_base is None:
                _attestation_base = await asyncio.to_thread(_collect_attestation_base)
    payload = deepcopy(_attestation_base)
    payload.update(
        {
            "schema_version": "aio_dna_run_release_attestation.v1",
            "attestation_id": str(execution_segment_id or uuid4()),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "worker_id": worker_id,
            "segment": "resume" if is_resume else "fresh",
        }
    )
    return payload


def reset_release_attestation_cache() -> None:
    """Reset process-local evidence for focused tests only."""

    global _attestation_base
    _attestation_base = None
