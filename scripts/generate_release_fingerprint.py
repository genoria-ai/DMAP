#!/usr/bin/env python3
"""Generate the canonical release fingerprint after a frontend build."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Sequence


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from infra.release_fingerprint import (  # noqa: E402
    RELEASE_FINGERPRINT_SCHEMA,
    canonical_json_bytes,
    compute_release_id,
    release_identity_material,
    sha256_bytes,
    validate_release_fingerprint,
)


_COMPILED_SUFFIXES = {".pyc", ".pyo"}
_EXCLUDED_PARTS = {
    "__pycache__",
    ".git",
    ".pytest_cache",
    ".venv",
    "node_modules",
    ".wheel",
}


def _excluded(path: Path) -> bool:
    return bool(_EXCLUDED_PARTS.intersection(path.parts)) or path.suffix in _COMPILED_SUFFIXES


def _iter_files(paths: Iterable[Path], *, exclude_names: set[str] | None = None):
    excluded_names = exclude_names or set()
    seen: set[Path] = set()
    for raw in paths:
        path = raw.resolve()
        if not path.exists():
            raise FileNotFoundError(f"release fingerprint input is absent: {raw}")
        candidates = [path] if path.is_file() else sorted(path.rglob("*"))
        for candidate in candidates:
            if (
                not candidate.is_file()
                or _excluded(candidate)
                or candidate.name in excluded_names
                or candidate in seen
            ):
                continue
            seen.add(candidate)
            yield candidate


def _component(paths: Iterable[Path], *, exclude_names: set[str] | None = None) -> dict[str, Any]:
    records: list[list[Any]] = []
    total_bytes = 0
    root = ROOT.resolve()
    for path in _iter_files(paths, exclude_names=exclude_names):
        data = path.read_bytes()
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            relative = PurePosixPath(path.name).as_posix()
        total_bytes += len(data)
        records.append([relative, sha256_bytes(data), len(data)])
    if not records:
        raise ValueError("release fingerprint component selected no files")
    records.sort(key=lambda item: item[0])
    return {
        "sha256": sha256_bytes(canonical_json_bytes(records)),
        "file_count": len(records),
        "total_bytes": total_bytes,
    }


def build_release_fingerprint(root: Path = ROOT) -> dict[str, Any]:
    root = root.resolve()
    frontend_dist = root / "webui" / "dist"
    if not (frontend_dist / "index.html").is_file():
        raise FileNotFoundError(
            "webui/dist/index.html is absent; build the production frontend first"
        )
    shared_runtime = [
        root / "Dockerfile",
        root / "pyproject.toml",
        root / "uv.lock",
        root / "alembic.ini",
        root / "contracts",
        root / "infra",
        root / "models",
        root / "migrations",
    ]
    payload: dict[str, Any] = {
        "schema_version": RELEASE_FINGERPRINT_SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "components": {
            "frontend_assets": _component(
                [frontend_dist], exclude_names={"release-fingerprint.json"}
            ),
            "api_source": _component(
                [
                    *shared_runtime,
                    root / "api_service",
                    root / "skills",
                    root / "agent_worker" / "prompts",
                    root / "agent_worker" / "biosafety_policy.md",
                    root / "agent_worker" / "skill_interaction_contract.py",
                    root / "agent_worker" / "skill_execution_contract.py",
                    root / "agent_worker" / "skill_manager.py",
                    root / "agent_worker" / "skill-index.json",
                    root / "scripts" / "start_api.sh",
                ]
            ),
            "worker_source": _component(
                [*shared_runtime, root / "agent_worker", root / "skills"]
            ),
            "contracts_skills": _component(
                [
                    root / "contracts",
                    root / "skills",
                    root / "agent_worker" / "skill-index.json",
                    root / "agent_worker" / "code-design-harness-registry.json",
                ]
            ),
            "sandbox_source": _component(
                [root / "sandbox" / "Dockerfile", root / "sandbox" / "Primerize"]
            ),
        },
    }
    payload["release_id"] = compute_release_id(payload)
    return validate_release_fingerprint(payload)


def _write_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    descriptor, temporary = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _reuse_stable_generation_time(
    payload: dict[str, Any], output: Path
) -> dict[str, Any]:
    """Keep one immutable release's public document byte-stable.

    ``generated_at`` is intentionally part of the public fingerprint document,
    even though it is not part of ``release_id``.  Re-running the generator
    while a release is being built must therefore not rewrite that timestamp
    when the component bytes are unchanged: otherwise a freshly rebuilt API
    image and the host-mounted frontend can report the same release ID but
    fail exact document binding.  Invalid/old output is ignored and receives
    a fresh timestamp from ``build_release_fingerprint``.
    """

    try:
        existing_raw = json.loads(output.read_text(encoding="utf-8"))
        existing = validate_release_fingerprint(existing_raw)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return payload

    if release_identity_material(existing) != release_identity_material(payload):
        return payload
    generated_at = existing.get("generated_at")
    if not isinstance(generated_at, str) or not generated_at.strip():
        return payload

    stable = dict(payload)
    stable["generated_at"] = generated_at
    # Keep the invariant explicit even though generated_at is outside the ID.
    stable["release_id"] = compute_release_id(stable)
    return validate_release_fingerprint(stable)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / ".release" / "release-fingerprint.json",
    )
    parser.add_argument(
        "--frontend-output",
        type=Path,
        default=ROOT / "webui" / "dist" / "release-fingerprint.json",
    )
    args = parser.parse_args(argv)
    output = args.output.expanduser().resolve()
    frontend_output = args.frontend_output.expanduser().resolve()
    payload = _reuse_stable_generation_time(
        build_release_fingerprint(ROOT), output
    )
    _write_atomic(output, payload)
    _write_atomic(frontend_output, payload)
    print(
        json.dumps(
            {
                "schema_version": payload["schema_version"],
                "release_id": payload["release_id"],
                "output": str(output),
                "frontend_output": str(frontend_output),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
