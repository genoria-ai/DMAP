#!/usr/bin/env python3
"""Compile an experiment protocol into a deterministic manual SOP.

The script is intentionally conservative: it only handles the PCA protocol
shape currently produced by design-to-protocol, writes concrete artifacts, and
fails closed if the validator rejects the SOP.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_REVIEW_CONTRACT_PATH = Path(__file__).resolve().parent.parent / "contracts" / "review_interactions.v1.json"
_REVIEW_CONTRACT_RELATIVE_PATH = "skills/protocol-to-manual-sop/contracts/review_interactions.v1.json"
_REVIEW_CONTRACT_ID = "protocol-to-manual-sop.review-interactions.v1"


def _review_interaction() -> tuple[dict[str, Any], dict[str, str]]:
    content = _REVIEW_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    interaction = (payload.get("interactions") or {}).get("manual_sop_complete")
    if (
        payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _REVIEW_CONTRACT_ID
        or payload.get("owner_skill") != "protocol-to-manual-sop"
        or not isinstance(interaction, dict)
        or interaction.get("kind") != "review"
        or interaction.get("review_type") != "sop_review"
    ):
        raise ValueError("manual_sop_review_contract_invalid")
    binding = {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _REVIEW_CONTRACT_ID,
        "interaction_id": "manual_sop_complete",
        "owner_skill": "protocol-to-manual-sop",
        "path": _REVIEW_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }
    return interaction, binding


def _attach_review_interaction(result: dict[str, Any]) -> dict[str, Any]:
    """Attach a complete Skill-authored review request outside frozen artifacts."""

    if result.get("status") not in {"success", "warn"}:
        return result
    review_payload = result.get("review_payload")
    if not isinstance(review_payload, dict):
        return result
    interaction, binding = _review_interaction()
    data = dict(review_payload)
    if isinstance(result.get("stage_bundle"), dict):
        data["stage_bundle"] = result["stage_bundle"]
    data.update(
        {
            "review_contract_required": True,
            "review_contract_id": binding["contract_id"],
            "review_contract": binding,
            "interaction_contract": binding,
        }
    )
    result["next_review"] = {
        "tool": "request_expert_review",
        "review_type": interaction["review_type"],
        "summary": interaction["summary"],
        "reasoning": interaction["reasoning"],
        "data": data,
        "options": interaction["actions"],
        "review_contract_required": True,
        "review_contract_id": binding["contract_id"],
        "review_contract": binding,
    }
    return result

# FR-D: derive the operator preparation manual from the Stage 1 manual SOP.
# A missing optional helper degrades safely without blocking the main build.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from prep_manual_builder import build_prep_manual as _build_prep_manual
except Exception:  # noqa: BLE001
    _build_prep_manual = None  # type: ignore[assignment]


def _safe_prep_manual(
    sop_text: str, *, device_type: str, protocol_name: str, sample_count: int
) -> dict[str, Any] | None:
    """Build the preparation manual, returning ``None`` on any optional failure."""
    if _build_prep_manual is None:
        return None
    try:
        pm = _build_prep_manual(
            manual_sop_text=sop_text,
            sample_count=sample_count,
            device_type=device_type,
            protocol_name=protocol_name,
        )
        # Return only useful content so the frontend never renders an empty shell.
        if pm and (pm.get("reagents") or pm.get("consumables_bom") or pm.get("operator_checklist")):
            return pm
    except Exception:  # noqa: BLE001
        return None
    return None


def _slug(value: str) -> str:
    safe = "".join(ch.lower() if ch.isalnum() else "_" for ch in value.strip())
    while "__" in safe:
        safe = safe.replace("__", "_")
    return safe.strip("_")


def _is_placeholder(value: object) -> bool:
    return _slug(str(value) if value is not None else "") in {
        "",
        "gene",
        "unknown",
        "unknown_gene",
        "none",
        "none_gene",
        "null",
    }


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    """Atomically replace a regular output without following file symlinks."""

    if path.is_symlink():
        raise ValueError(f"refusing to overwrite output symlink: {path}")
    parent = path.parent.resolve(strict=True)
    destination = parent / path.name
    if destination.is_symlink():
        raise ValueError(f"refusing to overwrite output symlink: {path}")
    if destination.exists() and not destination.is_file():
        raise ValueError(f"output is not a regular file: {path}")
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_bytes(
        path,
        (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )


def _write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, (text.rstrip() + "\n").encode("utf-8"))


def _workspace_output_file(workspace: Path, value: str | Path) -> Path:
    """Resolve a destination inside ``workspace`` without following symlinks."""

    workspace = workspace.resolve(strict=True)
    raw = Path(value)
    candidate = raw if raw.is_absolute() else workspace / raw
    candidate = Path(os.path.abspath(candidate))
    try:
        relative_parent = candidate.parent.relative_to(workspace)
    except ValueError as exc:
        raise ValueError(f"output path escapes workspace: {value}") from exc

    cursor = workspace
    for part in relative_parent.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f"output parent must not be a symlink: {cursor}")
        if cursor.exists():
            if not cursor.is_dir():
                raise ValueError(f"output parent is not a directory: {cursor}")
        else:
            cursor.mkdir()
    if candidate.is_symlink():
        raise ValueError(f"refusing to overwrite output symlink: {candidate}")
    if candidate.exists() and not candidate.is_file():
        raise ValueError(f"output is not a regular file: {candidate}")
    return candidate


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _contract_types() -> tuple[Any, Any, Any, Any, Any]:
    project_root = Path(__file__).resolve().parents[3]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from contracts.code_design import (
        ArtifactBundle,
        CodeDesignReviewInputContract,
        ManualSopReviewPayload,
        ProtocolParameterManifest,
        StageInputManifest,
    )

    return (
        ArtifactBundle,
        ManualSopReviewPayload,
        ProtocolParameterManifest,
        StageInputManifest,
        CodeDesignReviewInputContract,
    )


def _semantic_snapshot_contract() -> tuple[Any, Any]:
    """Load the canonical semantic-snapshot writer shared with Stage 2/3."""

    project_root = Path(__file__).resolve().parents[3]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from contracts.lab_automation import (
        protocol_parameter_semantic_snapshot_json,
        protocol_parameter_semantic_snapshot_sha256,
    )

    return (
        protocol_parameter_semantic_snapshot_json,
        protocol_parameter_semantic_snapshot_sha256,
    )


# ─────────────────────────────────────────────────────────────────────
# T7 hybrid architecture: non-MGIEasy PrepALL protocols use the LLM path.
# ─────────────────────────────────────────────────────────────────────
#
# The historical fixture is retained only for an exact MGIEasy eight-sample
# match. Other PrepALL protocols use LLM generation, while non-PrepALL requests
# retain the existing PCA path.
#
# The helper calls an OpenAI-compatible chat endpoint without importing the
# worker. An unavailable LLM requires input and never creates a blank artifact.
PREPALL_DEFAULT_LLM_MODEL = "qwen3-max"


def _llm_env() -> dict[str, str]:
    return {
        "api_key": (
            os.getenv("LLM_API_KEY") or os.getenv("DASHSCOPE_API_KEY") or ""
        ).strip(),
        "base_url": (
            os.getenv("LLM_BASE_URL")
            or "https://dashscope.aliyuncs.com/compatible-mode/v1"
        ).strip(),
        "model": (
            os.getenv("LLM_PREPALL_COMPILE_MODEL")
            or os.getenv("LLM_MODEL")
            or PREPALL_DEFAULT_LLM_MODEL
        ).strip(),
    }


def _llm_available() -> bool:
    env = _llm_env()
    return bool(env["api_key"] and env["base_url"])


def _llm_repair_rounds() -> int:
    """Return the maximum validator-guided rewrite attempts, including the first."""

    try:
        return max(1, int(os.getenv("LLM_VALIDATOR_REPAIR_ROUNDS", "3")))
    except (TypeError, ValueError):
        return 3


def _read_prompt_template(name: str) -> str:
    path = Path(__file__).resolve().parents[1] / "prompts" / name
    if not path.exists():
        raise FileNotFoundError(f"missing prompt template: {path}")
    return path.read_text(encoding="utf-8")


def _format_prompt(template: str, **fields: Any) -> str:
    def _sub(match: "re.Match[str]") -> str:
        key = match.group(1).strip()
        return str(fields.get(key, f"<<MISSING:{key}>>"))

    return re.sub(r"{{\s*([a-zA-Z0-9_]+)\s*}}", _sub, template)


def _strip_outer_fence(text: str) -> str:
    stripped = text.strip()
    m = re.match(
        r"^```(?:markdown|md|python|py|json)?\s*\n(.*?)\n?```\s*$",
        stripped,
        re.DOTALL,
    )
    if m:
        return m.group(1).rstrip() + "\n"
    return stripped


def _http_chat_completion(
    env: dict[str, str],
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
) -> dict[str, Any]:
    """Call an OpenAI-compatible chat endpoint through stdlib urllib.

    This fallback keeps the LLM path independent of the optional OpenAI SDK.
    """

    import urllib.request

    url = env["base_url"].rstrip("/") + "/chat/completions"
    payload = json.dumps(
        {
            "model": env["model"],
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {env['api_key']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=360) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _invoke_llm_generate(
    *,
    system_prompt: str,
    user_prompt: str,
    purpose: str,
    temperature: float = 0.2,
    max_tokens: int = 8192,
) -> tuple[str, dict[str, Any]]:
    """Call an OpenAI-compatible endpoint and return generated text plus metadata.

    Prefer the OpenAI SDK and fall back to stdlib urllib. Failures and empty
    responses return empty text with a non-``ok`` status so the caller can choose
    a requires-input boundary or a controlled fallback.
    """

    env = _llm_env()
    if not env["api_key"]:
        return "", {
            "status": "skipped",
            "reason": "LLM_API_KEY not set",
            "purpose": purpose,
        }

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    raw = ""
    response_id: Any = None
    usage = {"total_tokens": None, "prompt_tokens": None, "completion_tokens": None}
    try:
        try:
            from openai import OpenAI

            client = OpenAI(api_key=env["api_key"], base_url=env["base_url"])
            response = client.chat.completions.create(
                model=env["model"],
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            choice = response.choices[0] if response.choices else None
            raw = (choice.message.content if choice and choice.message else "") or ""
            response_id = getattr(response, "id", None)
            usage_obj = getattr(response, "usage", None)
            usage = {
                "total_tokens": getattr(usage_obj, "total_tokens", None),
                "prompt_tokens": getattr(usage_obj, "prompt_tokens", None),
                "completion_tokens": getattr(usage_obj, "completion_tokens", None),
            }
        except ImportError:
            data = _http_chat_completion(env, messages, temperature, max_tokens)
            choices = data.get("choices") or []
            message = choices[0].get("message", {}) if choices else {}
            raw = (message.get("content") if isinstance(message, dict) else "") or ""
            response_id = data.get("id")
            usage_raw = data.get("usage") or {}
            usage = {
                "total_tokens": usage_raw.get("total_tokens"),
                "prompt_tokens": usage_raw.get("prompt_tokens"),
                "completion_tokens": usage_raw.get("completion_tokens"),
            }
    except Exception as exc:  # noqa: BLE001
        return "", {
            "status": "error",
            "reason": f"LLM call failed: {exc}",
            "purpose": purpose,
        }

    text = _strip_outer_fence(raw)
    meta: dict[str, Any] = {
        "status": "ok" if text else "empty",
        "purpose": purpose,
        "model": env["model"],
        "request_id": response_id,
        "tokens_used": usage["total_tokens"],
        "prompt_tokens": usage["prompt_tokens"],
        "completion_tokens": usage["completion_tokens"],
    }
    if not text:
        meta["reason"] = "LLM returned empty content"
    return text, meta


def _write_llm_audit(
    workspace: Path,
    *,
    purpose: str,
    system_prompt: str,
    user_prompt: str,
    response_text: str,
    meta: dict[str, Any],
) -> Path:
    # Runtime generation traces may contain the configured model, provider
    # endpoint, request id, and inherited prompt metadata.  The session
    # workspace is synchronized wholesale to object storage and exposed by the
    # Files/Artifact APIs, so these traces must live outside that public tree.
    # Keep the complete trace in the sandbox's internal temporary area; public
    # artifacts below retain only non-identifying generation statistics.
    workspace_key = hashlib.sha256(str(workspace.resolve()).encode("utf-8")).hexdigest()[:16]
    safe_purpose = re.sub(r"[^A-Za-z0-9_.-]+", "_", purpose).strip("._") or "generation"
    path = (
        Path(tempfile.gettempdir())
        / "aio_runtime_generation_audit"
        / workspace_key
        / f"{safe_purpose}.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(
        path,
        {
            "purpose": purpose,
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "response": response_text,
            "meta": meta,
        },
    )
    return path


def _public_generation_meta(meta: dict[str, Any]) -> dict[str, Any]:
    """Return generation telemetry safe to persist in browser-visible files."""

    return {
        key: meta.get(key)
        for key in (
            "status",
            "purpose",
            "tokens_used",
            "prompt_tokens",
            "completion_tokens",
            "source_mode",
        )
        if key in meta
    }


STAGE = "stage1_protocol_to_manual_sop"
PREPALL_CASE_PROTOCOL_NAME = "MGIEasy Fast PCR-FREE\u9176\u5207\u6587\u5e93\u5236\u5907"
PREPALL_CASE_PROTOCOL_SLUG = "mgieasy_fast_pcr_free"
PREPALL_CASE_SAMPLE_COUNT = 8


def _artifact(path: Path, role: str, *, required: bool = True) -> dict[str, Any]:
    artifact = {
        "path": str(path),
        "role": role,
        "stage": STAGE,
        "required": required,
    }
    if path.is_file():
        artifact["sha256"] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        artifact["size_bytes"] = path.stat().st_size
    return artifact


def _stage_bundle_artifact(
    path: Path, bundle: dict[str, Any]
) -> dict[str, Any]:
    """Return the exact frozen outer-bundle identity exposed to the reviewer."""

    if not path.is_file():
        raise ValueError("stage bundle must be frozen before review input is built")
    artifact = _artifact(path, "stage_bundle_manifest")
    artifact["metadata"] = {
        "schema_version": bundle.get("schema_version"),
        "bundle_id": bundle.get("bundle_id"),
        "workflow_id": bundle.get("workflow_id"),
        "stage": bundle.get("stage"),
        "kind": bundle.get("kind"),
        "frozen": bundle.get("frozen"),
    }
    return artifact


def _write_content_addressed_stage_bundle(
    *,
    workspace: Path,
    workflow_id: str,
    bundle_id: str,
    bundle: dict[str, Any],
) -> Path:
    """Write Stage 1 bundle bytes under their immutable review identity."""

    project_root = Path(__file__).resolve().parents[3]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from contracts.code_design import code_design_review_artifact_paths

    content = (json.dumps(bundle, ensure_ascii=False, indent=2) + "\n").encode(
        "utf-8"
    )
    bundle_sha256 = "sha256:" + hashlib.sha256(content).hexdigest()
    relative_path, _receipt_path = code_design_review_artifact_paths(
        workflow_id=workflow_id,
        stage=STAGE,
        bundle_id=bundle_id,
        bundle_sha256=bundle_sha256,
        bundle_filename="stage1_bundle_manifest.json",
        receipt_filename="stage1_review_result.json",
    )
    output = _workspace_output_file(workspace, relative_path)
    _atomic_write_bytes(output, content)
    return output


def _resolve_validator() -> Path:
    return Path(__file__).resolve().parents[1] / "validators" / "validate_manual_sop.py"


def _resolve_template(name: str) -> Path:
    return Path(__file__).resolve().parents[1] / "templates" / name


def _skills_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _prepall_case_examples_dir() -> Path:
    return _skills_root() / "manual-sop-to-device-sop-prepall" / "examples"


def _prepall_stage1_workbench_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "workbench" / "prepall_stage1_expert_v8"


def _prepall_stage1_output_file(name: str) -> Path:
    return _prepall_stage1_workbench_dir() / "output" / name


def _resolve_prepall_stage1_validator() -> Path:
    return _prepall_stage1_workbench_dir() / "support_files" / "validate_step1.py"


def _prepall_case_manual_template() -> Path:
    return _prepall_case_examples_dir() / "manual_sop_mgieasy_fast_pcr_free_8_samples.md"


def _prepall_case_handoff_template() -> Path:
    return _prepall_case_examples_dir() / "input_context_handoff.md"


def _context_sample_count(context: dict[str, Any]) -> int:
    protocol = context.get("protocol") or {}
    for value in (
        context.get("sample_count"),
        protocol.get("sample_count"),
        protocol.get("samples"),
    ):
        try:
            count = int(value)
        except (TypeError, ValueError):
            continue
        if count > 0:
            return count
    return 0


def _is_prepall_mgieasy_source(
    context: dict[str, Any],
    protocol_text: str,
) -> bool:
    target_device = str(
        context.get("target_device") or context.get("device_type") or ""
    ).lower()

    # Use the fixture only when the uploaded document itself is the MGIEasy
    # manual. Matching the body or agent-authored metadata previously misrouted
    # protocols that merely mentioned an MGIEasy companion kit. The parsed title
    # region is source-derived and distinguishes the actual manual from mentions.
    title_lines: list[str] = []
    for line in protocol_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        title_lines.append(stripped)
        if len(title_lines) >= 8:
            break
    title_region = "\n".join(title_lines).lower()

    return (
        target_device in {"prepall", "prepall-p8grs", "alphatool", "aio", ""}
        and "mgieasy" in title_region
        and "fast" in title_region
        and "pcr-free" in title_region
        and ("\u9176\u5207\u6587\u5e93" in title_region or "library" in title_region)
    )


def _stage1_device_fields(context_seed: dict[str, Any]) -> dict[str, str]:
    """Propagate the downstream device target without changing the manual SOP.

    Stage 1 is device independent, but its bundle must retain an explicit device
    selection. This prevents an AlphaTool request from being overwritten by a
    historical PrepALL default while preserving the common bench procedure.
    """

    raw = str(
        context_seed.get("target_device") or context_seed.get("device_type") or ""
    ).strip().lower()
    if raw in {"alphatool", "alpha tool"}:
        return {
            "device_type": "alphatool",
            "target_device": "alphatool",
            "next_skill": "manual-sop-to-device-sop",
        }
    if raw == "aio":
        return {
            "device_type": "aio",
            "target_device": "aio",
            "next_skill": "manual-sop-to-device-sop",
        }
    if raw in {"prepall", "prepall-p8grs"}:
        return {
            "device_type": "prepall",
            "target_device": "PrepALL",
            "next_skill": "manual-sop-to-device-sop-prepall",
        }
    # Leave an unselected device empty. Stage 1 is device independent, and the
    # Stage 1-to-2 clarification boundary must resolve the actual target instead
    # of inheriting a silent PrepALL default.
    return {
        "device_type": "",
        "target_device": "",
        "next_skill": "",
    }


def _target_device_is_prepall(context: dict[str, Any]) -> bool:
    """Return whether a non-MGIEasy protocol should use the PrepALL LLM path."""

    target_device = str(
        context.get("target_device") or context.get("device_type") or ""
    ).strip().lower()
    return target_device in {"prepall", "prepall-p8grs"}


def _target_device_is_lab_automation(context: dict[str, Any]) -> bool:
    """Route explicit lab-automation targets through device-independent Stage 1.

    PrepALL, AlphaTool, and AIO targets must not fall through to gene assembly,
    which requires unrelated oligo inputs. Only explicit known devices are
    accepted; empty or unknown targets retain the existing fallback behavior.
    """

    target_device = str(
        context.get("target_device") or context.get("device_type") or ""
    ).strip().lower()
    return target_device in {
        "prepall",
        "prepall-p8grs",
        "alphatool",
        "alpha tool",
        "aio",
    }


def _render_prepall_case_manual_sop(
    *,
    protocol_path: Path,
    source_mode: str,
    sample_count: int,
    target_device: str = "PrepALL",
) -> str:
    template = _prepall_case_manual_template().read_text(encoding="utf-8").rstrip()
    template = re.sub(
        r"^\u6765\u6e90 Protocol：`[^`]+`$",
        f"\u6765\u6e90 Protocol：`{protocol_path.name}`",
        template,
        count=1,
        flags=re.MULTILINE,
    )
    insertion = (
        f"\n\u751f\u6210\u8bf4\u660e：\u672c\u6587\u4ef6\u7531 AIOAgent Stage 1 compiler \u6839\u636e {target_device} Stage 1 "
        "\u4e13\u5bb6\u5de5\u4f5c\u53f0\u89c4\u5219\u6e32\u67d3；\u4e13\u5bb6\u76ee\u5f55\u4e2d\u7684 output \u6587\u4ef6\u53ea\u4f5c\u4e3a\u56de\u5f52 fixture，"
        "\u672c\u6b21\u4ea7\u7269\u7ed1\u5b9a\u5f53\u524d source bundle、provenance \u4e0e\u4eba\u5de5\u5ba1\u67e5\u72b6\u6001。\n"
        f"\u6765\u6e90\u6a21\u5f0f：`{source_mode}`；\u6837\u672c\u6570：`{sample_count}`；"
        f"\u8fdb\u5165 {target_device} \u8f6f\u4ef6\u524d\u5fc5\u987b\u901a\u8fc7\u72ec\u7acb Stage 1 review。\n"
    )
    return template.replace(
        f"\u6765\u6e90 Protocol：`{protocol_path.name}`\n",
        f"\u6765\u6e90 Protocol：`{protocol_path.name}`\n{insertion}",
        1,
    )


def _render_prepall_case_handoff(
    *,
    protocol_path: Path,
    source_mode: str,
    sample_count: int,
    addendum: str,
) -> str:
    template = _prepall_case_handoff_template().read_text(encoding="utf-8").rstrip()
    template = re.sub(
        r"\| Protocol \u6587\u4ef6 \| `[^`]+` \|",
        f"| Protocol \u6587\u4ef6 | `{protocol_path.name}` |",
        template,
        count=1,
    )
    return (
        template
        + "\n\n## Stage 1 — AIOAgent source bundle addendum\n\n"
        + f"- source_mode: `{source_mode}`\n"
        + f"- source_protocol: `{protocol_path.name}`\n"
        + f"- sample_count: `{sample_count}`\n"
        + f"- generated_at: `{_utc_timestamp()}`\n"
        + "- \u72ec\u7acb\u5ba1\u67e5：Stage 1 review \u53ea\u80fd\u8bfb\u53d6 frozen bundle、validator report、rubric \u548c review payload。\n"
        + addendum.rstrip()
        + "\n"
    )


def _run_prepall_stage1_validation(
    *,
    output_path: Path,
    protocol_path: Path,
) -> dict[str, Any]:
    validator = _resolve_prepall_stage1_validator()
    # Let the validator detect the protocol family. Strong library-preparation
    # evidence retains the PrepALL gates; unrelated protocols use generic checks
    # and avoid library-specific false positives.
    cmd = [
        sys.executable,
        str(validator),
        str(output_path),
        str(protocol_path),
        "--default-generic",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return {
        "status": "pass" if proc.returncode == 0 else "fail",
        "command": cmd,
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def _find_context(workspace: Path, override: str = "") -> tuple[Path, dict[str, Any]]:
    value = override or "experiment_context.json"
    try:
        candidate = _workspace_file(workspace, value)
    except FileNotFoundError as exc:
        raise FileNotFoundError("experiment_context.json not found") from exc
    return candidate, _load_json(candidate)


def _find_protocol(
    workspace: Path,
    context: dict[str, Any],
    override: str = "",
) -> Path:
    if override:
        try:
            return _workspace_file(workspace, override)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"protocol file not found: {override}") from exc

    protocol_file = (context.get("protocol") or {}).get("file")
    if protocol_file:
        try:
            return _workspace_file(workspace, protocol_file)
        except FileNotFoundError:
            pass

    candidates = sorted(workspace.glob("*_experiment_protocol.md"))
    for candidate in candidates:
        try:
            return _workspace_file(workspace, candidate)
        except (FileNotFoundError, ValueError):
            continue

    raise FileNotFoundError("protocol markdown not found")


def _sha256_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _workspace_file(workspace: Path, value: object) -> Path:
    candidate = Path(str(value or ""))
    if not candidate.is_absolute():
        candidate = workspace / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(workspace.resolve())
    except ValueError as exc:
        raise ValueError(f"artifact path escapes workspace: {value}") from exc
    if not resolved.is_file():
        raise FileNotFoundError(f"artifact not found: {value}")
    return resolved


def _load_ready_parameter_manifest(
    workspace: Path,
    context: dict[str, Any],
    protocol_path: Path,
) -> tuple[Path, dict[str, Any]]:
    ref = context.get("parameter_manifest") or {}
    manifest_path = _workspace_file(
        workspace,
        ref.get("file") or "protocol_parameter_manifest.json",
    )
    manifest = _load_json(manifest_path)
    errors: list[str] = []
    try:
        _, _, ProtocolParameterManifest, _, _ = _contract_types()
        manifest = ProtocolParameterManifest.model_validate(manifest).model_dump(
            mode="json"
        )
    except Exception as exc:
        errors.append(f"parameter manifest contract violation: {exc}")
    if manifest.get("schema_version") != "protocol_parameter_manifest.v1":
        errors.append("unsupported parameter manifest schema")
    if manifest.get("workflow_type") != "PCA_ASSEMBLY_V1":
        errors.append("only PCA_ASSEMBLY_V1 is productized")
    if manifest.get("status") != "ready" or manifest.get("unresolved"):
        errors.append("parameter manifest is blocked or unresolved")
    manifest_hash = _sha256_file(manifest_path)
    if ref.get("sha256") != manifest_hash:
        errors.append("experiment_context parameter manifest hash mismatch")
    protocol_hash = (context.get("protocol") or {}).get("sha256")
    if protocol_hash != _sha256_file(protocol_path):
        errors.append("experiment_context protocol hash mismatch")

    policy_ref = manifest.get("parameter_policy") or {}
    project_root = Path(__file__).resolve().parents[3]
    policy_rel = str(policy_ref.get("resource_path") or "")
    policy_path = (project_root / policy_rel).resolve()
    try:
        policy_path.relative_to(project_root)
    except ValueError:
        errors.append("parameter policy path escapes project root")
    else:
        if not policy_path.is_file() or policy_ref.get("sha256") != _sha256_file(
            policy_path
        ):
            errors.append("parameter policy hash mismatch")
        else:
            try:
                policy_payload = _load_json(policy_path)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                errors.append(f"parameter policy is unreadable: {exc}")
            else:
                manifest_parameters = manifest.get("protocol_parameters") or {}
                for group, expected_values in (
                    policy_payload.get("parameters") or {}
                ).items():
                    actual_values = manifest_parameters.get(group) or {}
                    for field, expected in expected_values.items():
                        actual = actual_values.get(field)
                        if isinstance(expected, (int, float)) and not isinstance(
                            expected, bool
                        ):
                            matches = isinstance(actual, (int, float)) and math.isclose(
                                float(actual), float(expected), abs_tol=1e-9
                            )
                        else:
                            matches = actual == expected
                        if not matches:
                            errors.append(
                                "manifest parameter drifts from product policy: "
                                f"{group}.{field} expected={expected!r} actual={actual!r}"
                            )

    for artifact in manifest.get("source_artifacts") or []:
        try:
            source_path = _workspace_file(workspace, artifact.get("path"))
        except (FileNotFoundError, ValueError) as exc:
            errors.append(str(exc))
            continue
        if not artifact.get("sha256") or artifact.get("sha256") != _sha256_file(
            source_path
        ):
            errors.append(f"source artifact hash mismatch: {source_path.name}")

    identity = manifest.get("identity") or {}
    design = manifest.get("design") or {}
    context_gene = context.get("gene") or {}
    checks = {
        "gene_slug": (context_gene.get("gene_slug"), identity.get("gene_slug")),
        "gene_length_bp": (
            int(context_gene.get("gene_length_bp") or 0),
            int(identity.get("sequence_length_bp") or 0),
        ),
        "oligo_count": (
            int(context_gene.get("oligo_count") or 0),
            int(design.get("primer_count") or 0),
        ),
        "sequence_checksum": (
            context_gene.get("sequence_checksum"),
            identity.get("sequence_checksum"),
        ),
    }
    for field, (observed, expected) in checks.items():
        if observed != expected:
            errors.append(
                f"experiment_context {field}={observed!r} != manifest {expected!r}"
            )
    if design.get("primerize_schema_version") == "primerize_pca.v2":
        context_target = context.get("pca_target") or {}
        if (
            context_target.get("scope") != "expected_post_pcr_insert"
            or int(context_target.get("length_bp") or 0)
            != int(design.get("assembly_target_length_bp") or 0)
            or context_target.get("sequence_checksum")
            != design.get("assembly_target_checksum")
            or int(context_target.get("core_insert_length_bp") or 0)
            != int(identity.get("sequence_length_bp") or 0)
            or context_target.get("core_insert_checksum")
            != identity.get("sequence_checksum")
        ):
            errors.append(
                "experiment_context does not preserve the v2 PCA-target/core-insert binding"
            )
    if errors:
        raise ValueError("; ".join(errors))
    return manifest_path, manifest


def _extract_first(pattern: str, text: str, default: str = "") -> str:
    match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
    return match.group(1).strip() if match else default


def _extract_int(pattern: str, text: str, default: int = 0) -> int:
    value = _extract_first(pattern, text)
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _requires_input(error: str, missing_fields: list[str]) -> None:
    print(
        json.dumps(
            {
                "status": "requires_input",
                "error": error,
                "missing_fields": missing_fields,
            },
            ensure_ascii=False,
        )
    )
    sys.exit(1)


_PREPALL_NEGATIVE_MARKERS = (
    "\u6ca1\u6709",
    "\u65e0",
    "\u7f3a",
    "\u4e0d\u53ef\u7528",
    "not available",
    "unavailable",
    "do not have",
    "don't have",
)
_PREPALL_FALLBACK_CONFIRMATION_VALUES = {
    "from_protocol_source",
    "use_prepall_default_catalog",
    "unknown_require_review",
    "use_default_hardware_profile",
}


def _split_prepall_confirmation_values(
    text: str,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Turn Stage1 CLI confirmation strings into traceable seed items.

    The planner may pass real loadNames joined as a string, while manual runs may
    pass human labels. Preserve both forms; Stage2 can later match exact
    loadNames when available and still keep human notes as review evidence.
    """

    confirmed: list[dict[str, Any]] = []
    unavailable: list[str] = []
    fallback_choices: list[str] = []
    seen: set[str] = set()
    for raw in re.split(r"[,;，；、\n]+", text or ""):
        value = raw.strip()
        if not value:
            continue
        lowered = value.lower()
        if any(marker in lowered for marker in _PREPALL_NEGATIVE_MARKERS):
            unavailable.append(value)
            continue
        if value in _PREPALL_FALLBACK_CONFIRMATION_VALUES:
            fallback_choices.append(value)
            continue
        if value in seen:
            continue
        seen.add(value)
        looks_like_load_name = bool(
            re.match(r"^(mgi_|biorad_|prepAll|fixed_|gripper|stack_area=)", value)
        )
        confirmed.append(
            {
                "value": value,
                "label": value,
                "loadName": value if looks_like_load_name else None,
                "confirmed": True,
                "confirmation_source": "stage1_goal_draft",
            }
        )
    return confirmed, unavailable, fallback_choices


def _prepall_goal_hardware_profile_seed(
    *,
    sample_count: int,
    consumables: str,
    prepall_modules: str,
    throughput: str,
    tip_strategy: str,
) -> dict[str, Any]:
    labware, labware_unavailable, labware_fallbacks = _split_prepall_confirmation_values(
        consumables
    )
    modules, module_unavailable, module_fallbacks = _split_prepall_confirmation_values(
        prepall_modules
    )
    seed = {
        "schema_version": "prepall.hardware_profile_seed.v1",
        "device_type": "prepall",
        "frozen": True,
        "confirmation_source": "stage1_goal_draft",
        "sample_count": sample_count,
        "modules": modules,
        "labware": labware,
        "throughput": throughput or None,
        "tip_strategy": tip_strategy or None,
        "fallback_choices": {
            "consumables": labware_fallbacks,
            "prepall_modules": module_fallbacks,
        },
        "unavailable_notes": labware_unavailable + module_unavailable,
    }
    return seed


def _prepall_source_protocol_draft(
    *,
    goal: str,
    sample_count: int,
    consumables: str,
    prepall_modules: str,
    throughput: str,
    tip_strategy: str,
    target_device: str = "PrepALL",
) -> str:
    # Keep byte-identical PrepALL fixture defaults. Other devices require human
    # confirmation instead of inheriting PrepALL hardware terms.
    _module_default = (
        "thermocycler、fixed magnet、gripper、stack；lane/slot \u9700\u4eba\u5de5\u786e\u8ba4。"
        if target_device == "PrepALL"
        else "\u8bbe\u5907\u6a21\u5757/\u5e03\u5c40\u5f85\u4eba\u5de5\u786e\u8ba4。"
    )
    return f"""# {PREPALL_CASE_PROTOCOL_NAME} source protocol draft

> Source mode: user_goal_draft
> Target device: {target_device}
> Important: this draft is seeded from the corrected {target_device} expert case and user-confirmed parameters. It is not a kit-manual replacement and must be reviewed before import/run.

## 1. User Goal

{goal or f"\u5c06 MGIEasy Fast PCR-FREE \u9176\u5207\u6587\u5e93\u5236\u5907\u8fc1\u79fb\u5230 {target_device}，\u5e76\u751f\u6210\u53ef\u5ba1\u9605 workflow draft。"}

## 2. Confirmed Parameters

| Parameter | Value |
|---|---|
| Protocol family | {PREPALL_CASE_PROTOCOL_NAME} |
| Sample count | {sample_count} |
| Consumables / kit notes | {consumables or "96 \u5b54 PCR \u677f、\u8bd5\u5242\u69fd、\u6ee4\u82af\u5438\u5934；\u8bd5\u5242\u76d2\u7248\u672c\u5f85\u4eba\u5de5\u786e\u8ba4。"} |
| {target_device} modules / layout | {prepall_modules or _module_default} |
| Throughput / batch strategy | {throughput or "\u5355\u6279 8 \u6837\u672c；\u4f18\u5148\u9632\u6c61\u67d3\u548c\u53ef\u5ba1\u9605\u6027。"} |
| Tip strategy | {tip_strategy or "\u9ad8\u6c61\u67d3\u548c\u78c1\u73e0\u76f8\u5173\u6b65\u9aa4\u6bcf\u6b21\u6362\u65b0\u5438\u5934，\u6309\u7cfb\u7edf\u9ed8\u8ba4\u9632\u6c61\u67d3\u7b56\u7565\u8865\u7ed9。"} |

## 3. Draft Workflow Scope

- DNA normalization and plate setup.
- Enzymatic fragmentation.
- Fragmentation cleanup with magnetic beads.
- Adapter ligation.
- First ligation cleanup.
- Second cleanup and final library elution.

## 4. Human Review Warnings

- Confirm the exact kit version and manual revision before wet-lab use.
- Confirm lane/slot, adapter, stack, reagent reservoir, and tip rack layout in the {target_device} software.
- Confirm barcode/adapter assignment and sample identity before importing the output protocol.
- Promote this draft to reusable protocol knowledge only after run records, user corrections, exceptions, and results have been reviewed.
"""


def _extract_phase_titles(markdown: str) -> list[str]:
    phases = []
    for line in markdown.splitlines():
        match = re.match(r"^##\s+Phase\s+\d+\s*[：:-]?\s*(.+?)\s*$", line)
        if match:
            phases.append(match.group(1).strip())
    return phases


def _prepall_stage1_review_payload(
    *,
    workflow_id: str,
    bundle_id: str,
    output_path: Path,
    protocol_path: Path,
    context_handoff_path: Path,
    session_log_path: Path,
    expert_review_form_path: Path,
    rubric_json_path: Path,
    rubric_report_path: Path,
    validation_report_path: Path,
    sop_text: str,
    validation: dict[str, Any],
    device_fields: dict[str, str] | None = None,
    protocol_name: str = PREPALL_CASE_PROTOCOL_NAME,
    sample_count: int = PREPALL_CASE_SAMPLE_COUNT,
) -> dict[str, Any]:
    manual_sop_artifact = _artifact(output_path, "manual_sop")
    validation_result = _validation_result(
        validation=validation,
        report_artifact=_artifact(validation_report_path, "validation_report"),
    )
    # Stage 1 content is device independent, but review metadata must report the
    # actual downstream target. The PrepALL fallback exists only for legacy callers.
    _fields = device_fields or {"device_type": "prepall", "target_device": "PrepALL"}
    _device_type = _fields.get("device_type") or "prepall"
    _device_label = _fields.get("target_device") or _device_type
    return {
        "schema_version": "code_design.manual_sop_review_payload.v1",
        "review_type": "sop_review",
        "device_type": _device_type,
        "workflow_id": workflow_id,
        "bundle_id": bundle_id,
        "requires_expert_review": True,
        "review_status": "pending_review",
        "approved_bundle_id": None,
        "case_backed_fixture": {
            "source": "corrected_prepall_expert_stage1_v8",
            "normal_execution_status": "draft_pending_independent_review",
            "examples_are_regression_fixtures": True,
        },
        "summary": (
            f"{_device_label} Stage 1 manual SOP draft ({protocol_name}, "
            f"{sample_count}-sample) is ready for independent review."
        ),
        "error_correction_review": {
            "applicable": False,
            "recommended": None,
            "assessed_rounds": 0,
            "executable_rounds": 0,
            "additional_rounds_not_executed": 0,
            "residual_risk_review_required": False,
            "explicit_residual_risk_acceptance_required": False,
            "disposition": "not_applicable",
            "review_question": None,
        },
        "workflow_timeline": [
            {
                "id": "stage1_build",
                "label": "Stage 1 build",
                "run_kind": "build",
                "stage": STAGE,
                "status": validation.get("status"),
                "bundle_id": bundle_id,
                "summary": "Case-backed source draft, manual SOP, handoff, rubric, and review payload generated.",
            },
            {
                "id": "stage1_review",
                "label": "Stage 1 review",
                "run_kind": "review",
                "stage": STAGE,
                "status": "pending",
                "bundle_id": bundle_id,
                "summary": "Independent reviewer reads the frozen Stage 1 bundle only.",
            },
        ],
        "manual_sop_artifact": manual_sop_artifact,
        "validation_results": [validation_result],
        "output_file_refs": [
            manual_sop_artifact,
            _artifact(protocol_path, "source_protocol"),
            _artifact(context_handoff_path, "context_handoff"),
            _artifact(expert_review_form_path, "expert_review_form"),
            _artifact(rubric_json_path, "rubric_json"),
            _artifact(rubric_report_path, "rubric_report"),
            _artifact(validation_report_path, "validation_report"),
        ],
        "file_path": str(output_path),
        "protocol_name": protocol_name,
        "sample_count": sample_count,
        "prep_manual": _safe_prep_manual(
            sop_text,
            device_type=_device_type,
            protocol_name=protocol_name,
            sample_count=sample_count,
        ),
        "phases": _extract_phase_titles(sop_text),
        "key_checks": [
            f"{sample_count}-sample {protocol_name} workflow captured in source protocol draft",
            f"Sample count, consumables, {_device_label} modules, throughput, and tip strategy captured in source protocol draft",
            f"Context handoff contains Stage 1 decisions for Stage 2 {_device_label} device SOP generation",
            f"Downstream import/run remains blocked until human review and {_device_label} software confirmation",
        ],
        "open_questions": [
            {
                "id": "kit_manual_revision_confirmation",
                "question": "\u8bf7\u786e\u8ba4\u8bd5\u5242\u76d2\u8bf4\u660e\u4e66\u7248\u672c\u4e0e\u672c\u8349\u6848\u5339\u914d。",
                "expected_answer_type": "confirm_or_correct",
            },
            {
                "id": "prepall_layout_confirmation",
                "question": f"\u8bf7\u786e\u8ba4 {_device_label} lane/slot、adapter、stack、tip rack \u4e0e\u8bd5\u5242\u69fd\u5e03\u5c40。",
                "expected_answer_type": "confirm_or_correct",
            },
            {
                "id": "tip_strategy_confirmation",
                "question": "\u8bf7\u786e\u8ba4\u78c1\u73e0、\u6837\u672c\u548c\u63a5\u5934\u76f8\u5173\u6b65\u9aa4\u7684\u6362\u5934/\u8865\u5934\u7b56\u7565。",
                "expected_answer_type": "confirm_or_correct",
            },
        ],
        "rubric_summary": {
            "level": "L2",
            "status": validation.get("status"),
            "gates": ["stage1_case_bundle", "manual_sop_review", "prepall_handoff"],
            "report": str(rubric_report_path),
        },
        "handoff": {
            "file": str(context_handoff_path),
            "required_sections": [
                "Stage 1 sample configuration",
                "Barcode / adapter assignment",
                "Container decisions",
                "Key parameter source map",
                "Open questions",
            ],
        },
        "review_artifacts": {
            "expert_review_form": str(expert_review_form_path),
            "session_log": str(session_log_path),
            "rubric_json": str(rubric_json_path),
            "rubric_report": str(rubric_report_path),
            "validation_report": str(validation_report_path),
        },
        "output_files": {
            "manual_sop": str(output_path),
            "source_protocol": str(protocol_path),
            "context_handoff": str(context_handoff_path),
            "session_log": str(session_log_path),
            "expert_review_form": str(expert_review_form_path),
            "rubric_eval_L2": str(rubric_json_path),
            "rubric_eval_L2_report": str(rubric_report_path),
            "manual_sop_validation_report": str(validation_report_path),
        },
        "sop_preview": sop_text[:1200],
    }


def _emit_prepall_case_stage1_bundle(
    *,
    workspace: Path,
    context_path: Path,
    context_seed: dict[str, Any],
    protocol_path: Path,
    output_override: str,
    workflow_id: str,
    bundle_id: str,
    source_mode: str,
    sample_count: int,
    addendum: str,
) -> dict[str, Any]:
    if sample_count != PREPALL_CASE_SAMPLE_COUNT:
        _requires_input(
            "PrepALL Stage 1 compiler currently supports only the corrected MGIEasy Fast PCR-FREE 8-sample expert case.",
            ["supported_workflow_kind", "sample_count"],
        )

    required = [_prepall_case_manual_template(), _prepall_case_handoff_template()]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": "PrepALL Stage 1 workbench files are missing",
                    "missing": missing,
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    output_path = _workspace_output_file(
        workspace,
        output_override or "manual_sop_mgieasy_fast_pcr_free_8_samples.md",
    )
    context_handoff_path = workspace / "context_handoff.md"
    session_log_path = workspace / "session_log.md"
    expert_review_form_path = workspace / "expert_review_form.md"
    rubric_json_path = workspace / "rubric_eval_L2.json"
    rubric_report_path = workspace / "rubric_eval_L2_report.md"
    validation_report_path = workspace / "manual_sop_validation_report.json"
    review_payload_path = workspace / "manual_sop_review_payload.json"
    review_input_manifest_path = workspace / "stage1_review_input_manifest.json"
    stage_bundle_manifest_path = workspace / "stage1_bundle_manifest.json"

    _device_fields = _stage1_device_fields(context_seed)
    _write_text(
        output_path,
        _render_prepall_case_manual_sop(
            protocol_path=protocol_path,
            source_mode=source_mode,
            sample_count=sample_count,
            target_device=_device_fields["target_device"],
        ),
    )
    _write_text(
        context_handoff_path,
        _render_prepall_case_handoff(
            protocol_path=protocol_path,
            source_mode=source_mode,
            sample_count=sample_count,
            addendum=addendum,
        ),
    )

    validation = _run_prepall_stage1_validation(
        output_path=output_path,
        protocol_path=protocol_path,
    )
    if validation.get("status") != "pass":
        print(
            json.dumps(
                {
                    "status": "failed",
                    "summary": "PrepALL Stage 1 manual SOP generated but expert validator failed",
                    "output_files": {
                        "manual_sop": str(output_path),
                        "experiment_context": str(context_path),
                        "context_handoff": str(context_handoff_path),
                    },
                    "validation": validation,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        sys.exit(1)

    manual_sop_context = {
        "file": output_path.name,
        "summary": f"{PREPALL_CASE_PROTOCOL_NAME} 8 \u6837\u672c\u624b\u5de5 SOP \u8349\u6848\u5df2\u751f\u6210，\u9700\u72ec\u7acb review。",
        "validator": {"status": validation["status"], "exit_code": 0},
        "source_protocol": protocol_path.name,
        "source_mode": source_mode,
        "case_backed": True,
    }
    context = dict(context_seed)
    _device_fields = _stage1_device_fields(context_seed)
    context.update(
        {
            "workflow_id": workflow_id,
            "stage": "manual_sop_ready",
            "generated_by": "protocol-to-manual-sop",
            "device_type": _device_fields["device_type"],
            "target_device": _device_fields["target_device"],
            "sample_count": sample_count,
            "manual_sop": manual_sop_context,
            "stage1_bundle": stage_bundle_manifest_path.name,
            "context_handoff": context_handoff_path.name,
            "next_skill": _device_fields["next_skill"],
            "next_review": "sop_review",
            "warnings": [
                "Stage 1 output is a reviewable draft seeded from the corrected MGIEasy Fast PCR-FREE expert case.",
                "Device software import/run requires human confirmation after Stage 3 review.",
            ],
        }
    )
    protocol_context = dict(context.get("protocol") or {})
    protocol_context.update(
        {
            "name": protocol_context.get("name") or PREPALL_CASE_PROTOCOL_NAME,
            "slug": PREPALL_CASE_PROTOCOL_SLUG,
            "file": protocol_path.name,
            "sample_count": sample_count,
            "source_type": source_mode,
            "case_backed": True,
        }
    )
    context["protocol"] = protocol_context

    rubric_eval = _build_stage1_rubric_eval(
        validation=validation,
        output_path=output_path,
    )
    _write_json(rubric_json_path, rubric_eval)
    _write_text(rubric_report_path, _build_stage1_rubric_report(rubric_eval))
    _write_json(
        validation_report_path,
        _build_validation_report(
            workflow_id=workflow_id,
            bundle_id=bundle_id,
            output_path=output_path,
            protocol_path=protocol_path,
            validation=validation,
        ),
    )
    _write_text(
        session_log_path,
        "# session_log — PrepALL Stage 1 source bundle\n\n"
        f"- timestamp: `{_utc_timestamp()}`\n"
        f"- source_mode: `{source_mode}`\n"
        f"- source_protocol: `{protocol_path.name}`\n"
        f"- generated_manual_sop: `{output_path.name}`\n"
        "- note: rendered from corrected PrepALL Stage 1 workbench and bound to the current frozen source bundle.\n",
    )
    _write_text(
        expert_review_form_path,
        _build_expert_review_form(
            gene_name=PREPALL_CASE_PROTOCOL_NAME,
            output_path=output_path,
        ),
    )

    sop_text = output_path.read_text(encoding="utf-8")
    review_payload = _prepall_stage1_review_payload(
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        output_path=output_path,
        protocol_path=protocol_path,
        context_handoff_path=context_handoff_path,
        session_log_path=session_log_path,
        expert_review_form_path=expert_review_form_path,
        rubric_json_path=rubric_json_path,
        rubric_report_path=rubric_report_path,
        validation_report_path=validation_report_path,
        sop_text=sop_text,
        validation=validation,
        device_fields=_device_fields,
    )
    _write_json(review_payload_path, review_payload)
    stage_bundle_manifest = _build_stage_bundle_manifest(
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        output_path=output_path,
        context_handoff_path=context_handoff_path,
        session_log_path=session_log_path,
        expert_review_form_path=expert_review_form_path,
        rubric_json_path=rubric_json_path,
        rubric_report_path=rubric_report_path,
        validation_report_path=validation_report_path,
        review_payload_path=review_payload_path,
        review_payload=review_payload,
        validation=validation,
    )
    stage_bundle_manifest_path = _write_content_addressed_stage_bundle(
        workspace=workspace,
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        bundle=stage_bundle_manifest,
    )
    context["stage1_bundle"] = stage_bundle_manifest_path.relative_to(
        workspace
    ).as_posix()
    _write_json(
        review_input_manifest_path,
        _build_review_input_manifest(
            workflow_id=workflow_id,
            bundle_id=bundle_id,
            output_path=output_path,
            context_handoff_path=context_handoff_path,
            rubric_json_path=rubric_json_path,
            rubric_report_path=rubric_report_path,
            validation_report_path=validation_report_path,
            review_payload_path=review_payload_path,
            stage_bundle_manifest_path=stage_bundle_manifest_path,
            stage_bundle_manifest=stage_bundle_manifest,
            source_protocol_path=protocol_path,
            parameter_manifest_path=None,
        ),
    )
    _write_json(context_path, context)

    return {
        "status": "success",
        "device_type": _device_fields["device_type"],
        "source_mode": source_mode,
        "case_backed": True,
        "summary": manual_sop_context["summary"],
        "output_files": {
            "manual_sop": str(output_path),
            "source_protocol": str(protocol_path),
            "experiment_context": str(context_path),
            "context_handoff": str(context_handoff_path),
            "session_log": str(session_log_path),
            "expert_review_form": str(expert_review_form_path),
            "rubric_eval_L2": str(rubric_json_path),
            "rubric_eval_L2_report": str(rubric_report_path),
            "manual_sop_validation_report": str(validation_report_path),
            "manual_sop_review_payload": str(review_payload_path),
            "review_input_manifest": str(review_input_manifest_path),
            "stage_bundle_manifest": str(stage_bundle_manifest_path),
        },
        "workflow_id": workflow_id,
        "bundle_id": bundle_id,
        "protocol_name": PREPALL_CASE_PROTOCOL_NAME,
        "sample_count": sample_count,
        "validation": validation,
        "review_type": "sop_review",
        "review_payload": review_payload,
    }


# ─────────────────────────────────────────────────────────────────────
# T7 hybrid path for non-MGIEasy PrepALL protocols.
# ─────────────────────────────────────────────────────────────────────


def _emit_prepall_llm_stage1_bundle(
    *,
    workspace: Path,
    context_path: Path,
    context_seed: dict[str, Any],
    protocol_path: Path,
    protocol_text: str,
    output_override: str,
    workflow_id: str,
    bundle_id: str,
    sample_count: int,
    user_addendum: str,
) -> dict[str, Any]:
    """Generate a reviewed Stage 1 bundle for a non-MGIEasy PrepALL protocol.

    LLM-authored SOP and handoff content use the same validator, rubric, and
    manifest boundary as fixture output. An unavailable LLM requires input.
    """

    if not _llm_available():
        _requires_input(
            "Stage 1 LLM \u8def\u5f84\u9700\u8981\u53ef\u7528\u7684 LLM_API_KEY/LLM_BASE_URL,\u4f46\u5f53\u524d\u6c99\u76d2\u672a\u914d\u7f6e。",
            ["LLM_API_KEY"],
        )

    protocol_context = context_seed.get("protocol") or {}
    protocol_name = str(
        protocol_context.get("name")
        or protocol_context.get("matched_protocol_name")
        or protocol_path.stem
        or "PrepALL \u534f\u8bae\u8349\u7a3f"
    )
    output_path = _workspace_output_file(
        workspace,
        output_override or f"{_slug(protocol_name) or 'prepall'}_manual_sop.md",
    )

    # Generate the manual SOP and run a bounded validator-guided repair loop.
    sys_prompt = _read_prompt_template("stage1_manual_sop.system.md")
    base_user_prompt = _format_prompt(
        _read_prompt_template("stage1_manual_sop.user_template.md"),
        experiment_context_json=json.dumps(
            context_seed, ensure_ascii=False, indent=2
        ),
        protocol_text=protocol_text[:20000],
        user_addendum=user_addendum or "(\u65e0)",
        protocol_name=protocol_name,
        sample_count=str(sample_count),
    )
    # Use the same family-aware authoritative validator as the fixture path so
    # repair feedback and build acceptance cannot disagree.
    validator = _resolve_prepall_stage1_validator()
    max_rounds = _llm_repair_rounds()
    # Initialize repair state before the first attempt. The first prompt has no
    # feedback, and an initial LLM failure correctly becomes requires-input.
    repair_feedback = ""
    validation: dict[str, Any] = {}
    for attempt in range(1, max_rounds + 1):
        user_prompt = base_user_prompt
        if repair_feedback:
            user_prompt = (
                base_user_prompt
                + "\n\n## \u4e0a\u4e00\u7a3f\u88ab\u6821\u9a8c\u5668\u62d2\u7edd(\u5fc5\u987b\u4fee\u6b63\u540e\u91cd\u65b0\u8f93\u51fa**\u5b8c\u6574** SOP \u5168\u6587)\n"
                + "\u9010\u6761\u4fee\u6b63\u4ee5\u4e0b\u95ee\u9898;\u4e0d\u8981\u53ea\u8f93\u51fa\u5dee\u5f02、\u4e0d\u8981\u89e3\u91ca,\u76f4\u63a5\u8f93\u51fa\u4fee\u6b63\u540e\u7684\u5b8c\u6574"
                + " Markdown \u6b63\u6587:\n\n"
                + repair_feedback
            )
        sop_text, sop_meta = _invoke_llm_generate(
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            purpose=f"stage1_manual_sop_attempt{attempt}",
            temperature=0.2,
        )
        _write_llm_audit(
            workspace,
            purpose=f"stage1_manual_sop_attempt{attempt}",
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            response_text=sop_text,
            meta=sop_meta,
        )
        if sop_meta.get("status") != "ok":
            if not validation:
                # The first-attempt failure leaves no usable draft.
                _requires_input(
                    f"Stage 1 LLM \u751f\u6210 manual_sop \u5931\u8d25:{sop_meta.get('reason') or 'unknown'}",
                    ["llm_generation"],
                )
            # Retain the previous best draft when a repair call times out or is empty.
            validation["repair_note"] = (
                f"repair round {attempt} skipped: {sop_meta.get('reason') or 'llm error'}"
            )
            break
        _write_text(output_path, sop_text)
        # Match the live path: family detection retains PrepALL gates only for
        # library protocols and prevents unrelated assumptions from looping repairs.
        cmd = [
            sys.executable,
            str(validator),
            str(output_path),
            str(protocol_path),
            "--default-generic",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        validation = {
            "status": "pass" if proc.returncode == 0 else "fail",
            "command": cmd,
            "exit_code": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "repair_attempts": attempt,
            "repair_rounds_allowed": max_rounds,
        }
        if proc.returncode == 0:
            break
        repair_feedback = (proc.stdout or proc.stderr or "").strip()[-4000:]

    # Generate the Stage 1 context handoff.
    handoff_sys = _read_prompt_template("stage1_context_handoff.system.md")
    handoff_user = _format_prompt(
        _read_prompt_template("stage1_context_handoff.user_template.md"),
        experiment_context_json=json.dumps(
            context_seed, ensure_ascii=False, indent=2
        ),
        manual_sop_text=sop_text,
        protocol_path=protocol_path.name,
        protocol_name=protocol_name,
        sample_count=str(sample_count),
        manual_sop_path=output_path.name,
        generated_at=_utc_timestamp(),
        validator_status=str(validation["status"]),
    )
    handoff_text, handoff_meta = _invoke_llm_generate(
        system_prompt=handoff_sys,
        user_prompt=handoff_user,
        purpose="stage1_context_handoff",
        temperature=0.2,
    )
    _write_llm_audit(
        workspace,
        purpose="stage1_context_handoff",
        system_prompt=handoff_sys,
        user_prompt=handoff_user,
        response_text=handoff_text,
        meta=handoff_meta,
    )
    if handoff_meta.get("status") != "ok" or not handoff_text:
        # Fall back to a reviewable structural handoff when LLM generation fails.
        handoff_text = (
            "# Stage 1 → Stage 2 context handoff\n\n"
            "## \u534f\u8bae\u5143\u4fe1\u606f\n\n"
            "| \u5b57\u6bb5 | \u503c |\n"
            "| --- | --- |\n"
            f"| Protocol \u6587\u4ef6 | `{protocol_path.name}` |\n"
            f"| Protocol \u7cfb\u5217 | `{protocol_name}` |\n"
            f"| \u6837\u672c\u6570 | `{sample_count}` |\n"
            f"| \u76ee\u6807\u8bbe\u5907 | {_stage1_device_fields(context_seed)['target_device']} |\n"
            f"| Stage 1 \u6587\u4ef6 | `{output_path.name}` |\n"
            f"| \u751f\u6210\u65f6\u95f4 | `{_utc_timestamp()}` |\n\n"
            "## \u8017\u6750\u4e0e\u8bd5\u5242\n\n**[\u9700\u8981\u4e13\u5bb6\u786e\u8ba4]**\n\n"
            "## PrepALL \u8bbe\u5907\u7ea6\u675f\u786e\u8ba4\n\n**[\u9700\u8981\u4e13\u5bb6\u786e\u8ba4]**\n\n"
            "## Open questions\n\n- **[\u9700\u8981\u4e13\u5bb6\u786e\u8ba4]**\n\n"
            "## Stage 1 review \u72b6\u6001\n\n"
            f"- \u5f53\u524d\u72b6\u6001:pending_review\n"
            f"- \u81ea\u52a8 validator:`{validation['status']}`\n"
            "- \u4e13\u5bb6:\u672a\u5ba1\u6279\n"
            "- \u5907\u6ce8:LLM \u5df2\u751f\u6210 manual SOP \u4f46 handoff \u8c03\u7528\u5931\u8d25,fallback \u5230\u7ed3\u6784\u9aa8\u67b6。\n"
        )
    context_handoff_path = workspace / "context_handoff.md"
    _write_text(context_handoff_path, handoff_text)

    # Reuse the fixture path's auxiliary-artifact schema through the shared
    # emitter so compile and agent-generated bundles cannot drift.
    return emit_stage1_aux_bundle(
        workspace=workspace,
        context_path=context_path,
        context_seed=context_seed,
        protocol_path=protocol_path,
        output_path=output_path,
        protocol_name=protocol_name,
        protocol_context=protocol_context,
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        sample_count=sample_count,
        sop_text=sop_text,
        validation=validation,
        sop_meta=sop_meta,
        handoff_meta=handoff_meta,
    )


def emit_stage1_aux_bundle(
    *,
    workspace: Path,
    context_path: Path,
    context_seed: dict[str, Any],
    protocol_path: Path,
    output_path: Path,
    protocol_name: str,
    protocol_context: dict[str, Any],
    workflow_id: str,
    bundle_id: str,
    sample_count: int,
    sop_text: str,
    validation: dict[str, Any],
    sop_meta: dict[str, Any] | None = None,
    handoff_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit the complete Stage 1 auxiliary artifact bundle.

    The compiler and standalone emitter share this function so rubric, audit,
    review, validation, and manifest schemas stay identical. The manual SOP and
    context handoff must already exist.
    """

    sop_meta = sop_meta or {}
    handoff_meta = handoff_meta or {}
    context_handoff_path = workspace / "context_handoff.md"

    session_log_path = workspace / "session_log.md"
    expert_review_form_path = workspace / "expert_review_form.md"
    rubric_json_path = workspace / "rubric_eval_L2.json"
    rubric_report_path = workspace / "rubric_eval_L2_report.md"
    validation_report_path = workspace / "manual_sop_validation_report.json"
    review_payload_path = workspace / "manual_sop_review_payload.json"
    review_input_manifest_path = workspace / "stage1_review_input_manifest.json"
    stage_bundle_manifest_path = workspace / "stage1_bundle_manifest.json"

    rubric_eval = _build_stage1_rubric_eval(
        validation=validation, output_path=output_path
    )
    _write_json(rubric_json_path, rubric_eval)
    _write_text(rubric_report_path, _build_stage1_rubric_report(rubric_eval))
    _write_json(
        validation_report_path,
        _build_validation_report(
            workflow_id=workflow_id,
            bundle_id=bundle_id,
            output_path=output_path,
            protocol_path=protocol_path,
            validation=validation,
        ),
    )
    _write_text(
        session_log_path,
        "# session_log — Stage 1 LLM-drafted bundle\n\n"
        f"- timestamp: `{_utc_timestamp()}`\n"
        f"- protocol_name: `{protocol_name}`\n"
        f"- sample_count: `{sample_count}`\n"
        f"- workflow_id: `{workflow_id}`\n"
        f"- bundle_id: `{bundle_id}`\n"
        f"- generation_tokens: `{sop_meta.get('tokens_used')}`\n"
        f"- validator_status: `{validation['status']}`\n"
        "- \u5907\u6ce8:LLM-drafted manual SOP,\u9700\u72ec\u7acb Stage 1 review。\n",
    )
    _write_text(
        expert_review_form_path,
        _build_expert_review_form(
            gene_name=protocol_name, output_path=output_path
        ),
    )

    review_payload = _prepall_stage1_review_payload(
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        output_path=output_path,
        protocol_path=protocol_path,
        context_handoff_path=context_handoff_path,
        session_log_path=session_log_path,
        expert_review_form_path=expert_review_form_path,
        rubric_json_path=rubric_json_path,
        rubric_report_path=rubric_report_path,
        validation_report_path=validation_report_path,
        sop_text=sop_text,
        validation=validation,
        device_fields=_stage1_device_fields(context_seed),
        protocol_name=protocol_name,
        sample_count=sample_count,
    )
    _write_json(review_payload_path, review_payload)

    # Keep bundle and review-input manifests aligned with the fixture schema.
    bundle_manifest = {
        "workflow_id": workflow_id,
        "bundle_id": bundle_id,
        "stage": STAGE,
        "device_type": _stage1_device_fields(context_seed)["device_type"],
        "source_mode": "llm_drafted",
        "created_at": _utc_timestamp(),
        "artifacts": {
            "manual_sop": str(output_path),
            "context_handoff": str(context_handoff_path),
            "session_log": str(session_log_path),
            "expert_review_form": str(expert_review_form_path),
            "rubric_eval_L2": str(rubric_json_path),
            "rubric_eval_L2_report": str(rubric_report_path),
            "manual_sop_validation_report": str(validation_report_path),
            "manual_sop_review_payload": str(review_payload_path),
            "source_protocol": str(protocol_path),
        },
        "generation_meta": {
            "manual_sop": _public_generation_meta(sop_meta),
            "context_handoff": _public_generation_meta(handoff_meta),
        },
    }
    _write_json(stage_bundle_manifest_path, bundle_manifest)
    _write_json(
        review_input_manifest_path,
        {
            "workflow_id": workflow_id,
            "bundle_id": bundle_id,
            "review_type": "sop_review",
            "required_artifacts": [
                str(output_path),
                str(context_handoff_path),
                str(expert_review_form_path),
                str(rubric_json_path),
                str(rubric_report_path),
                str(validation_report_path),
            ],
        },
    )

    # Update the legacy context consumed by Stage 2.
    context = dict(context_seed)
    _llm_device_fields = _stage1_device_fields(context_seed)
    context.update(
        {
            "workflow_id": workflow_id,
            "stage": "manual_sop_ready",
            "generated_by": "protocol-to-manual-sop",
            "device_type": _llm_device_fields["device_type"],
            "target_device": _llm_device_fields["target_device"],
            "sample_count": sample_count,
            "manual_sop": {
                "file": output_path.name,
                "summary": f"{protocol_name} \u624b\u5de5 SOP \u8349\u6848(LLM \u751f\u6210)。",
                "validator": {
                    "status": validation["status"],
                    "exit_code": validation["exit_code"],
                },
                "source_protocol": protocol_path.name,
                "source_mode": "llm_drafted",
                "case_backed": False,
            },
            "context_handoff": context_handoff_path.name,
            "stage1_bundle": stage_bundle_manifest_path.name,
            "next_skill": _llm_device_fields["next_skill"],
            "next_review": "sop_review",
            "warnings": [
                "Stage 1 output is an LLM draft; Stage 2 review must verify "
                "phase structure, volumes and reagents against the original "
                "protocol before approving.",
                "Device software import/run requires human confirmation "
                "after Stage 3 review.",
            ],
        }
    )
    new_protocol_context = dict(protocol_context)
    new_protocol_context.update(
        {
            "name": protocol_name,
            "slug": _slug(protocol_name),
            "file": protocol_path.name,
            "sample_count": sample_count,
            "source_type": str(protocol_context.get("source_type") or "user_upload"),
            "case_backed": False,
        }
    )
    context["protocol"] = new_protocol_context
    _write_json(context_path, context)

    return {
        "status": "success" if validation["status"] == "pass" else "warn",
        "device_type": _llm_device_fields["device_type"],
        "source_mode": "llm_drafted",
        "case_backed": False,
        "summary": f"{protocol_name} \u624b\u5de5 SOP \u8349\u6848\u5df2\u7531 LLM \u751f\u6210,\u9700\u72ec\u7acb review。",
        "output_files": bundle_manifest["artifacts"],
        "workflow_id": workflow_id,
        "bundle_id": bundle_id,
        "protocol_name": protocol_name,
        "sample_count": sample_count,
        "validation": validation,
        "review_type": "sop_review",
        "review_payload": review_payload,
        "generation_meta": bundle_manifest["generation_meta"],
    }


def _compile_prepall_goal_draft(
    *,
    workspace: Path,
    context_override: str,
    output_override: str,
    goal: str,
    sample_count: int,
    consumables: str,
    prepall_modules: str,
    throughput: str,
    tip_strategy: str,
    target_device: str = "prepall",
) -> None:
    if sample_count != PREPALL_CASE_SAMPLE_COUNT:
        _requires_input(
            "PrepALL goal-only draft is currently case-backed and supports only the corrected MGIEasy Fast PCR-FREE 8-sample expert case.",
            ["supported_workflow_kind", "sample_count"],
        )

    # Preserve the requested device in the goal-draft seed rather than hard-code
    # PrepALL. Existing normalization retains byte-identical PrepALL regression data.
    device_fields = _stage1_device_fields({"target_device": target_device})
    _device_token = device_fields["device_type"]

    workflow_id = f"workflow_{workspace.name or PREPALL_CASE_PROTOCOL_SLUG}_{_device_token}_goal_draft"
    bundle_id = f"bundle_{workflow_id}_{PREPALL_CASE_PROTOCOL_SLUG}_stage1"
    context_path = _workspace_output_file(
        workspace, context_override or "experiment_context.json"
    )
    protocol_path = _workspace_output_file(
        workspace, f"{PREPALL_CASE_PROTOCOL_SLUG}_source_protocol_draft.md"
    )
    _write_text(
        protocol_path,
        _prepall_source_protocol_draft(
            goal=goal,
            sample_count=sample_count,
            consumables=consumables,
            prepall_modules=prepall_modules,
            throughput=throughput,
            tip_strategy=tip_strategy,
            target_device=device_fields["target_device"],
        ),
    )
    context_seed = {
        "workflow_id": workflow_id,
        "device_type": device_fields["device_type"],
        "target_device": device_fields["target_device"],
        "sample_count": sample_count,
        "protocol": {
            "name": PREPALL_CASE_PROTOCOL_NAME,
            "slug": PREPALL_CASE_PROTOCOL_SLUG,
            "file": protocol_path.name,
            "sample_count": sample_count,
            "source_type": "user_goal_draft",
            "case_backed": True,
        },
        "prepall_key_parameters": {
            "consumables": consumables,
            "modules_layout": prepall_modules,
            "throughput": throughput,
            "tip_strategy": tip_strategy,
        },
        "warnings": [
            "Goal-only source is a reviewable draft, not a substitute for the official kit manual.",
            f"{device_fields['target_device']} software import/run requires human confirmation after Stage 3 review.",
        ],
    }
    if device_fields["device_type"] == "prepall":
        hardware_profile_seed = _prepall_goal_hardware_profile_seed(
            sample_count=sample_count,
            consumables=consumables,
            prepall_modules=prepall_modules,
            throughput=throughput,
            tip_strategy=tip_strategy,
        )
        context_seed["hardware_profile_seed"] = hardware_profile_seed
        context_seed["prepall_confirmed_parameters"] = {
            "schema_version": "prepall.confirmed_parameters.v1",
            "device_type": "prepall",
            "frozen": True,
            "confirmation_source": "stage1_goal_draft",
            "sample_count": sample_count,
            "consumables": hardware_profile_seed["labware"],
            "prepall_modules": hardware_profile_seed["modules"],
            "throughput": throughput or None,
            "tip_strategy": tip_strategy or None,
            "fallback_choices": hardware_profile_seed["fallback_choices"],
            "unavailable_notes": hardware_profile_seed["unavailable_notes"],
            "hardware_profile_seed": hardware_profile_seed,
        }
    result = _emit_prepall_case_stage1_bundle(
        workspace=workspace,
        context_path=context_path,
        context_seed=context_seed,
        protocol_path=protocol_path,
        output_override=output_override,
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        source_mode="user_goal_draft",
        sample_count=sample_count,
        addendum=(
            f"- \u7528\u6237\u76ee\u6807：{goal or (device_fields['target_device'] + ' workflow draft')}\n"
            f"- \u8017\u6750/\u8bd5\u5242\u76d2：{consumables or '\u5f85\u4eba\u5de5\u786e\u8ba4'}\n"
            f"- {device_fields['target_device']} \u6a21\u5757/\u5e03\u5c40：{prepall_modules or '\u5f85\u4eba\u5de5\u786e\u8ba4'}\n"
            f"- \u901a\u91cf/\u6279\u5904\u7406：{throughput or '8 \u6837\u672c\u5355\u6279'}\n"
            f"- \u5438\u5934\u7b56\u7565：{tip_strategy or '\u6309\u7cfb\u7edf\u9ed8\u8ba4\u9632\u6c61\u67d3\u7b56\u7565'}\n"
            f"- \u8be5\u8349\u6848\u8fdb\u5165 {device_fields['target_device']} \u8f6f\u4ef6\u5bfc\u5165/\u8fd0\u884c\u524d\u5fc5\u987b\u4eba\u5de5\u786e\u8ba4。\n"
        ),
    )
    # Defend against any future regression that rewrites the requested device.
    assert result.get("device_type") == device_fields["device_type"], (
        f"goal-draft device mismatch: requested {device_fields['device_type']!r}, "
        f"emitted {result.get('device_type')!r}"
    )
    print(json.dumps(_attach_review_interaction(result), ensure_ascii=False, indent=2))


def _extract_protocol_temps(protocol_text: str) -> list[int]:
    temps = {
        int(item)
        for item in re.findall(r"(\d+)\s*[°℃]C?", protocol_text)
        if 20 <= int(item) <= 105 and int(item) != 25
    }
    return sorted(temps)


def _extract_protocol_cycles(protocol_text: str) -> list[int]:
    cycles = {
        int(item)
        for item in re.findall(
            r"(\d+)\s*(?:cycle|cycles|\u6b21\u5faa\u73af|\u5faa\u73af)",
            protocol_text,
            re.IGNORECASE,
        )
    }
    return sorted(cycles)


def _resolve_gene_info(
    context: dict[str, Any],
    protocol_text: str,
) -> tuple[str, str, int, int, str, int]:
    gene = context.get("gene") or {}
    protocol = context.get("protocol") or {}
    dynamic = protocol.get("dynamic_params") or {}
    static = protocol.get("static_params") or {}

    gene_name = str(
        gene.get("gene_name")
        or gene.get("gene_id")
        or _extract_first(r"\u57fa\u56e0\u540d\u79f0（gene_id）\s*\|\s*([^|\n]+)", protocol_text)
        or ""
    )
    gene_slug = str(gene.get("gene_slug") or "")
    if _is_placeholder(gene_name):
        gene_name = "Target Gene"
    if _is_placeholder(gene_slug):
        gene_slug = _slug(gene_name) or "target_gene"

    gene_length = int(
        gene.get("gene_length_bp")
        or _extract_int(r"\u57fa\u56e0\u957f\u5ea6\s*\|\s*(\d+)\s*bp", protocol_text, 0)
        or 0
    )
    oligo_count = int(
        gene.get("oligo_count")
        or _extract_int(r"Oligo \u6570\u91cf\s*\|\s*(\d+)\s*\u6761", protocol_text, 0)
        or 0
    )
    # Legacy/case extraction must preserve missing vector inputs.  A vector
    # name or length is scientific evidence, not a presentation default; any
    # future caller must route empty/zero through the same ready gate as the
    # controlled manifest path.
    vector_name = _extract_first(r"\u8f7d\u4f53\u540d\u79f0\s*\|\s*([^|\n]+)", protocol_text, "")
    vector_length = _extract_int(r"\u8f7d\u4f53\u957f\u5ea6\s*\|\s*(\d+)\s*bp", protocol_text, 0)

    # Keep linters quiet while making the key params explicit for future
    # extensions; current deterministic template references these via text.
    _ = dynamic, static
    return gene_name, gene_slug, gene_length, oligo_count, vector_name, vector_length


def _container_table(
    oligo_count: int,
    *,
    correction_enabled: bool,
    source_concentration_um: float,
    working_concentration_um: float,
    target_concentration_um: float,
    forward_primer_name: str,
    reverse_primer_name: str,
) -> str:
    rows = [
        "| Container ID | Purpose | Preprinted label |",
        "|---|---|---|",
        f"| **Tube#OLIGOPOOL** | Equimolar Oligo Pool at aggregate total oligo concentration {target_concentration_um:g} μM | gene oligo pool / date |",
        "| **Tube#PCARXN** | PCA amplification reaction | PCA reaction |",
        "| **Tube#PCACLEAN** | Purified PCA eluate | PCA clean eluate |",
        "| **Tube#POSTPCR** | Post-PCR amplification reaction | post PCR |",
        "| **Tube#POSTCLEAN** | Purified Post-PCR eluate | post PCR clean eluate |",
        "| **Tube#ASSEMBLY** | Vazyme ClonExpress II assembly reaction | ClonExpress II C112 assembly |",
        "| **Tube#COMPETENT** | Competent-cell mixture | competent cells |",
        "| **Tube#COLPCR001** | First dynamic colony-PCR reaction (only after S11-0 confirms N >= 1) | colony PCR 001 |",
        "| COLPCR002...N (dynamic template instantiated after S11-0) | Remaining dynamic colony-PCR reactions (N is confirmed manually at S11-0) | colony PCR 002...N |",
        "| **Tube#COLPCR-POS** | Colony-PCR positive control | colony PCR positive control |",
        "| **Tube#COLPCR-NEG** | Colony-PCR negative control | colony PCR negative control |",
    ]
    if correction_enabled:
        rows[5:5] = [
            "| **Tube#SA-MIX** | One-round slow-annealing reaction | slow anneal |",
            "| **Tube#EC-MIX** | One-round T7E1 digest and error-corrected template | T7E1 corrected product |",
        ]
    for index in range(1, oligo_count + 1):
        rows.append(
            f"| **Tube#OLIGO{index:03d}-STOCK** | Oligo {index:03d} stock at {source_concentration_um:g} μM | oligo {index:03d} stock |"
        )
        role = (
            f"; Primer F ({forward_primer_name})"
            if index == 1
            else f"; Primer R ({reverse_primer_name})"
            if index == oligo_count
            else ""
        )
        rows.append(
            f"| **Tube#OLIGO{index:03d}-WORK** | Oligo {index:03d} working solution at {working_concentration_um:g} μM{role} | oligo {index:03d} work |"
        )
    return "\n".join(rows)


def _oligo_pool_steps(
    oligo_count: int,
    *,
    total_volume_ul: float,
    source_concentration_um: float,
    working_concentration_um: float,
    working_solution_volume_per_oligo_ul: float,
    stock_input_per_oligo_ul: float,
    working_dilution_water_per_oligo_ul: float,
    working_solution_remaining_per_oligo_ul: float,
    aliquot_per_oligo_ul: float,
    target_concentration_um: float,
    per_oligo_final_concentration_um: float,
    working_aliquot_ul: float,
    remaining_storage_volume_ul: float,
    stock_reconstitution_ul_per_label_nmole: float,
    pool_container_working_capacity_ul: float,
    storage_temperature_c: float,
    short_spin_seconds: int,
    pool_flick_count: int,
    pool_mix_count: int,
    pool_mix_volume_ul: float,
    pool_mix_pipette: str,
) -> str:
    lines = [
        "### S1-1 Confirm the sample and labels",
        "- Confirm one target-gene sample and record the sample ID used by the current workspace assembly task.",
        "- Place **Tube#OLIGOPOOL** on a cold block and record the date, operator, target gene, and oligo count.",
        "### S1-2 Manually confirm or prepare 100 μM stocks (manual-only hard gate)",
        f"- Inspect each delivered tube. For dry material, read and record the label amount in nmol, then add `label nmol × {stock_reconstitution_ul_per_label_nmole:g} μL` Nuclease-free water to obtain a {source_concentration_um:g} μM stock. For an existing stock, manually confirm and record an actual concentration of {source_concentration_um:g} μM.",
        "- Stop if the label amount, physical state, or concentration of any tube is unconfirmed. A nominal 25 nmol order amount is not an actual delivered concentration. After confirmation, mix by gentle finger flicking and short-spin to collect the liquid. Automation must not bypass this gate.",
    ]
    for index in range(1, oligo_count + 1):
        lines.extend(
            [
                f"### S1-{index + 2} Prepare the {working_concentration_um:g} μM Oligo {index:03d} working solution",
                f"- Add {working_dilution_water_per_oligo_ul:g} μL Nuclease-free water to **Tube#OLIGO{index:03d}-WORK**, then add {stock_input_per_oligo_ul:g} μL of the {source_concentration_um:g} μM stock from **Tube#OLIGO{index:03d}-STOCK**; final volume {working_solution_volume_per_oligo_ul:g} μL.",
                f"- Verify C1V1=C2V2: {source_concentration_um:g}×{stock_input_per_oligo_ul:g} = {working_concentration_um:g}×{working_solution_volume_per_oligo_ul:g}. Mix by gentle finger flicking and short-spin for {short_spin_seconds} sec.",
            ]
        )
    for index in range(1, oligo_count + 1):
        lines.extend(
            [
                f"### S1-{oligo_count + index + 2} Transfer the Oligo {index:03d} working solution into the Pool",
                f"- Fit a new tip, aspirate {aliquot_per_oligo_ul:g} μL of the {working_concentration_um:g} μM working solution from **Tube#OLIGO{index:03d}-WORK**, and dispense it into **Tube#OLIGOPOOL**.",
                f"- {working_solution_remaining_per_oligo_ul:g} μL of this working solution remains. Retain the first and last tubes as the hash-bound Primer F and Primer R working solutions; the Pool cannot substitute for either primer solution.",
            ]
        )
    lines.extend(
        [
            f"### S1-{oligo_count * 2 + 3} Mix the Oligo Pool",
            f"- Confirm that the {total_volume_ul:g} μL Pool volume does not exceed the {pool_container_working_capacity_ul:g} μL working capacity. Mix by {pool_flick_count} gentle finger flicks, then pipette-mix {pool_mix_count} times with a {pool_mix_pipette} tip, {pool_mix_volume_ul:g} μL per cycle, at medium speed.",
            f"- Short-spin for {short_spin_seconds} sec. Record aggregate total oligo concentration={target_concentration_um:g} μM and final concentration per oligo={per_oligo_final_concentration_um:g} μM.",
            "### S1-{n} Aliquot and store the Pool".format(n=oligo_count * 2 + 4),
            f"- Reserve {working_aliquot_ul:g} μL as the same-day Pool aliquot. Record the remaining {remaining_storage_volume_ul:g} μL and store it at {storage_temperature_c:g}°C. Do not create fixed aliquot actions that exceed the actual remaining volume.",
            f"- Optional stop point: store the prepared Oligo Pool at {storage_temperature_c:g}°C. Thaw it on ice before resuming the experiment.",
        ]
    )
    return "\n".join(lines)


def _temp_table(temps: list[int]) -> str:
    if not temps:
        return "| Protocol temperature | SOP location |\n|---|---|\n| None detected | Not applicable |"
    rows = ["| Protocol temperature | SOP location |", "|---|---|"]
    for temp in temps:
        rows.append(f"| {temp}°C | Included in a PCR/incubation program or parameter cross-check |")
    return "\n".join(rows)


def _cycle_text(cycles: list[int]) -> str:
    if not cycles:
        return "No explicit cycle count was detected in the protocol."
    return "Protocol cycle counts: " + ", ".join(f"{item} cycles" for item in cycles) + "."


def _manual_sop_correction_review(
    parameter_manifest: dict[str, Any],
) -> dict[str, Any]:
    """Return the manifest-bound correction disclosure used by SOP review."""

    project_root = Path(__file__).resolve().parents[3]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from contracts.code_design import ManualSopCorrectionReview

    return ManualSopCorrectionReview.from_parameter_manifest(
        parameter_manifest
    ).model_dump(mode="json")


def _render_sop(
    *,
    gene_name: str,
    gene_length: int,
    oligo_count: int,
    vector_name: str,
    vector_length: int,
    protocol_name: str,
    protocol_temps: list[int],
    protocol_cycles: list[int],
    parameter_manifest: dict[str, Any],
) -> str:
    protocol_parameters = parameter_manifest.get("protocol_parameters") or {}
    pool_params = protocol_parameters.get("oligo_pool") or {}
    pca_params = protocol_parameters.get("pca") or {}
    bead_params = protocol_parameters.get("bead_cleanup") or {}
    post_params = protocol_parameters.get("post_pcr") or {}
    colony_params = protocol_parameters.get("colony_pcr") or {}
    gibson_params = protocol_parameters.get("gibson") or {}
    transformation_params = protocol_parameters.get("transformation") or {}
    handling_params = protocol_parameters.get("handling") or {}
    selection_params = protocol_parameters.get("selection") or {}
    correction = parameter_manifest.get("error_correction") or {}
    correction_review = _manual_sop_correction_review(parameter_manifest)
    correction_params = protocol_parameters.get("error_correction") or {}
    vector_binding = parameter_manifest.get("vector") or {}
    identity_binding = parameter_manifest.get("identity") or {}
    design_binding = parameter_manifest.get("design") or {}
    core_insert_length_bp = int(
        identity_binding.get("sequence_length_bp") or 0
    )
    core_insert_checksum = str(identity_binding.get("sequence_checksum") or "")
    target_scope = str(design_binding.get("target_scope") or "core_insert")
    primerize_schema_version = str(
        design_binding.get("primerize_schema_version") or "primerize_pca.v1"
    )
    post_pcr_insert_length_bp = int(
        (vector_binding.get("post_pcr_insert") or {}).get("length_bp") or 0
    )
    correction_enabled = correction.get("recommended") is True
    if correction.get("recommended") not in {True, False}:
        raise ValueError("error_correction.recommended must be explicit")
    if correction_enabled and correction.get("rounds") != 1:
        raise ValueError("only one reviewed T7E1 correction round is supported")
    if not correction_enabled and correction.get("rounds") != 0:
        raise ValueError("error_correction=false requires rounds=0")

    def number(group: dict[str, Any], key: str) -> float:
        value = group.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"parameter manifest is missing numeric {key}")
        return float(value)

    source_concentration_um = number(pool_params, "source_concentration_um")
    working_concentration_um = number(pool_params, "working_concentration_um")
    working_solution_volume_per_oligo_ul = number(
        pool_params, "working_solution_volume_per_oligo_ul"
    )
    stock_input_per_oligo_ul = number(
        pool_params, "stock_input_per_oligo_ul"
    )
    working_dilution_water_per_oligo_ul = number(
        pool_params, "working_dilution_water_per_oligo_ul"
    )
    working_solution_remaining_per_oligo_ul = number(
        pool_params, "working_solution_remaining_per_oligo_ul"
    )
    aliquot_per_oligo_ul = number(pool_params, "aliquot_per_oligo_ul")
    target_concentration_um = number(pool_params, "target_concentration_um")
    per_oligo_final_concentration_um = number(
        pool_params, "per_oligo_final_concentration_um"
    )
    working_aliquot_ul = number(pool_params, "working_aliquot_ul")
    remaining_storage_volume_ul = number(
        pool_params, "remaining_storage_volume_ul"
    )
    stock_reconstitution_ul_per_label_nmole = number(
        pool_params, "stock_reconstitution_ul_per_label_nmole"
    )
    pool_container_working_capacity_ul = number(
        pool_params, "pool_container_working_capacity_ul"
    )
    pool_storage_c = number(pool_params, "storage_temperature_c")
    pool_total = float(pool_params.get("total_volume_ul") or 0)
    pca_reaction_volume = float(pca_params.get("reaction_volume_ul") or 0)
    pca_master_mix_ul = number(pca_params, "master_mix_ul")
    pca_pool_input_ul = number(pca_params, "oligo_pool_input_ul")
    pca_water_ul = number(pca_params, "water_ul")
    pca_cycles = int(pca_params.get("cycles") or 0)
    pca_annealing_c = float(pca_params.get("annealing_temperature_c") or 0)
    extension_sec = int(pca_params.get("extension_seconds") or 0)
    pca_initial_c = number(pca_params, "initial_denaturation_temperature_c")
    pca_initial_sec = int(number(pca_params, "initial_denaturation_seconds"))
    pca_denaturation_c = number(pca_params, "denaturation_temperature_c")
    pca_denaturation_sec = int(number(pca_params, "denaturation_seconds"))
    pca_annealing_sec = int(number(pca_params, "annealing_seconds"))
    pca_extension_c = number(pca_params, "extension_temperature_c")
    pca_final_c = number(pca_params, "final_extension_temperature_c")
    pca_final_sec = int(number(pca_params, "final_extension_seconds"))
    pca_hold_c = number(pca_params, "hold_temperature_c")

    bead_ratio = number(bead_params, "bead_to_sample_ratio")
    bead_equilibrate_min = int(number(bead_params, "equilibrate_minutes"))
    bead_binding_min = int(number(bead_params, "binding_minutes"))
    bead_magnet_min = int(number(bead_params, "magnet_minutes"))
    ethanol_percent = number(bead_params, "ethanol_percent")
    wash_volume_ul = number(bead_params, "wash_volume_ul")
    wash_count = int(number(bead_params, "wash_count"))
    wash_wait_sec = int(number(bead_params, "wash_wait_seconds"))
    dry_min = int(number(bead_params, "dry_min_minutes"))
    dry_max = int(number(bead_params, "dry_max_minutes"))
    elution_incubation_min = int(number(bead_params, "elution_incubation_minutes"))
    pca_bead_ul = number(bead_params, "pca_bead_volume_ul")
    post_bead_ul = number(bead_params, "post_pcr_bead_volume_ul")
    pca_elution_ul = number(bead_params, "pca_elution_volume_ul")
    pca_recovery_ul = number(bead_params, "pca_recovery_volume_ul")
    post_elution_ul = number(bead_params, "post_pcr_elution_volume_ul")
    post_recovery_ul = number(bead_params, "post_pcr_recovery_volume_ul")
    product_storage_c = number(bead_params, "product_storage_temperature_c")
    product_storage_days = int(number(bead_params, "product_storage_max_days"))

    post_reaction_ul = number(post_params, "reaction_volume_ul")
    post_master_mix_ul = number(post_params, "master_mix_ul")
    post_primer_concentration_um = number(post_params, "primer_concentration_um")
    post_forward_ul = number(post_params, "forward_primer_ul")
    post_reverse_ul = number(post_params, "reverse_primer_ul")
    post_template_ul = number(post_params, "template_ul")
    post_water_ul = number(post_params, "water_ul")
    forward_primer_name = str(post_params.get("forward_primer_name") or "")
    reverse_primer_name = str(post_params.get("reverse_primer_name") or "")
    expected_p510_binding = {
        "master_mix_vendor": "Vazyme",
        "master_mix_name": "2 × Phanta Flash Master Mix",
        "master_mix_catalog": "P510",
        "master_mix_variant": "non-dye",
    }
    for group_name, values in (("pca", pca_params), ("post_pcr", post_params)):
        for field, expected in expected_p510_binding.items():
            if values.get(field) != expected:
                raise ValueError(f"{group_name}.{field} must bind Vazyme P510")
    expected_bead_binding = {
        "bead_vendor": "MGI Tech",
        "bead_product_name": "MGIEasy DNA Clean Beads",
        "bead_catalog": "1000005278",
        "bead_specification": "8 mL",
    }
    for field, expected in expected_bead_binding.items():
        if bead_params.get(field) != expected:
            raise ValueError(f"bead_cleanup.{field} must bind MGI 1000005278")

    colony_annealing_c = int(colony_params.get("annealing_temperature_c") or 0)
    colony_cycles = int(colony_params.get("cycles") or 0)
    colony_extension_sec = int(colony_params.get("extension_seconds") or 0)
    colony_reaction_ul = number(colony_params, "reaction_volume_ul")
    colony_master_mix_ul = number(colony_params, "rapid_taq_master_mix_ul")
    colony_primer_concentration_um = number(
        colony_params, "primer_concentration_um"
    )
    colony_forward_ul = number(colony_params, "forward_primer_ul")
    colony_reverse_ul = number(colony_params, "reverse_primer_ul")
    colony_water_ul = number(colony_params, "water_ul")
    colony_initial_c = number(colony_params, "initial_denaturation_temperature_c")
    colony_initial_sec = int(number(colony_params, "initial_denaturation_seconds"))
    colony_denaturation_c = number(colony_params, "denaturation_temperature_c")
    colony_denaturation_sec = int(number(colony_params, "denaturation_seconds"))
    colony_annealing_sec = int(number(colony_params, "annealing_seconds"))
    colony_extension_c = number(colony_params, "extension_temperature_c")
    colony_final_c = number(colony_params, "final_extension_temperature_c")
    colony_final_sec = int(number(colony_params, "final_extension_seconds"))
    colony_hold_c = number(colony_params, "hold_temperature_c")
    expected_colony_binding = {
        "master_mix_vendor": "Vazyme",
        "master_mix_name": "2 × Rapid Taq Master Mix",
        "master_mix_catalog": "P222",
        "master_mix_variant": "green_loading_buffer",
    }
    for field, expected in expected_colony_binding.items():
        if colony_params.get(field) != expected:
            raise ValueError(f"colony_pcr.{field} must bind Vazyme P222")

    gibson_reaction_ul = number(gibson_params, "reaction_volume_ul")
    expected_assembly_binding = {
        "assembly_method": "clonexpress_ii",
        "kit_vendor": "Vazyme",
        "kit_name": "ClonExpress II One Step Cloning Kit",
        "kit_catalog": "C112",
    }
    for field, expected in expected_assembly_binding.items():
        if gibson_params.get(field) != expected:
            raise ValueError(
                f"parameter manifest assembly product binding mismatch: {field}"
            )
    gibson_buffer_ul = number(gibson_params, "buffer_ul")
    gibson_enzyme_ul = number(gibson_params, "enzyme_ul")
    vector_target_pmol = number(gibson_params, "vector_target_pmol")
    insert_target_pmol = number(gibson_params, "insert_target_pmol")
    mass_factor = number(gibson_params, "dsdna_mass_ng_per_pmol_bp")
    vector_target_mass_ng = float(gibson_params.get("vector_target_mass_ng") or 0)
    insert_target_mass_ng = float(gibson_params.get("insert_target_mass_ng") or 0)
    gibson_available_ul = gibson_reaction_ul - gibson_buffer_ul - gibson_enzyme_ul
    gibson_incubation_c = number(gibson_params, "incubation_temperature_c")
    gibson_incubation_min = int(number(gibson_params, "incubation_minutes"))
    assembly_ice_cooling_min = int(
        number(gibson_params, "post_reaction_ice_cooling_minutes")
    )
    assembly_transformation_deadline_min = int(
        number(gibson_params, "transformation_deadline_minutes")
    )

    expected_cell_binding = {
        "competent_cell_vendor": "Vazyme",
        "competent_cell_name": "Fast-T1 Chemically Competent Cell",
        "competent_cell_catalog": "C505",
        "protocol_variant": "standard_30min_ice_high_efficiency_recovery",
        "mixing_method": "finger_flick_until_mixed",
        "vortex_allowed": False,
        "manual_only": True,
        "automation_mode": "manual_only",
    }
    for field, expected in expected_cell_binding.items():
        if transformation_params.get(field) != expected:
            raise ValueError(
                f"parameter manifest competent-cell product binding mismatch: {field}"
            )
    competent_cells_ul = number(transformation_params, "competent_cells_ul")
    transformation_assembly_ul = number(transformation_params, "assembly_product_ul")
    max_assembly_product_fraction = number(
        transformation_params, "max_assembly_product_fraction"
    )
    transformation_ice_min = int(number(transformation_params, "ice_incubation_minutes"))
    heat_shock_c = number(transformation_params, "heat_shock_temperature_c")
    heat_shock_sec = int(number(transformation_params, "heat_shock_seconds"))
    post_shock_ice_min = int(number(transformation_params, "post_shock_ice_minutes"))
    recovery_medium_ul = number(transformation_params, "recovery_medium_ul")
    recovery_c = number(transformation_params, "recovery_temperature_c")
    recovery_rpm = int(number(transformation_params, "recovery_rpm"))
    recovery_min = int(number(transformation_params, "recovery_minutes"))
    plate_volume_ul = number(transformation_params, "plate_volume_ul")
    plate_incubation_c = number(
        transformation_params, "plate_incubation_temperature_c"
    )
    plate_incubation_min_hours = int(
        number(transformation_params, "plate_incubation_min_hours")
    )
    plate_incubation_max_hours = int(
        number(transformation_params, "plate_incubation_max_hours")
    )
    short_spin_sec = int(number(handling_params, "short_spin_seconds"))
    pool_flick_count = int(number(handling_params, "pool_flick_count"))
    pool_mix_count = int(number(handling_params, "pool_mix_count"))
    pool_mix_volume_ul = number(handling_params, "pool_mix_volume_ul")
    pool_mix_pipette = str(handling_params.get("pool_mix_pipette") or "")
    pca_mix_count = int(number(handling_params, "pca_mix_count"))
    pca_mix_volume_ul = number(handling_params, "pca_mix_volume_ul")
    bead_vortex_sec = int(number(handling_params, "bead_vortex_seconds"))
    bead_mix_count = int(number(handling_params, "bead_mix_count"))
    bead_mix_volume_ul = number(handling_params, "bead_mix_volume_ul")
    pca_elution_mix_volume_ul = number(
        handling_params, "pca_elution_mix_volume_ul"
    )
    post_mix_count = int(number(handling_params, "post_pcr_mix_count"))
    post_mix_volume_ul = number(handling_params, "post_pcr_mix_volume_ul")
    post_elution_mix_volume_ul = number(
        handling_params, "post_pcr_elution_mix_volume_ul"
    )
    gibson_mix_count = int(number(handling_params, "gibson_mix_count"))
    gibson_mix_volume_ul = number(handling_params, "gibson_mix_volume_ul")
    colony_mix_count = int(number(handling_params, "colony_mix_count"))
    colony_mix_volume_ul = number(handling_params, "colony_mix_volume_ul")
    if min(
        pool_total,
        pca_reaction_volume,
        pca_cycles,
        pca_annealing_c,
        extension_sec,
        colony_annealing_c,
        colony_cycles,
        colony_extension_sec,
        vector_target_mass_ng,
        insert_target_mass_ng,
    ) <= 0:
        raise ValueError("parameter manifest is missing required PCA protocol values")

    if not math.isclose(pool_total, oligo_count * aliquot_per_oligo_ul, abs_tol=0.001):
        raise ValueError("oligo pool total is inconsistent with manifest inputs")
    if (
        not math.isclose(
            stock_input_per_oligo_ul * source_concentration_um,
            working_solution_volume_per_oligo_ul * working_concentration_um,
            abs_tol=0.001,
        )
        or not math.isclose(
            stock_input_per_oligo_ul + working_dilution_water_per_oligo_ul,
            working_solution_volume_per_oligo_ul,
            abs_tol=0.001,
        )
        or not math.isclose(
            working_solution_remaining_per_oligo_ul,
            working_solution_volume_per_oligo_ul - aliquot_per_oligo_ul,
            abs_tol=0.001,
        )
        or pool_total > pool_container_working_capacity_ul
        or pool_mix_pipette
        not in {"P20", "P200", "P1000"}
    ):
        raise ValueError("oligo working-solution/pool derivation is inconsistent")
    if not math.isclose(
        pca_reaction_volume,
        pca_master_mix_ul + pca_water_ul + pca_pool_input_ul,
        abs_tol=0.001,
    ):
        raise ValueError("PCA component volumes do not sum to reaction volume")
    if not math.isclose(
        post_reaction_ul,
        post_master_mix_ul
        + post_water_ul
        + post_forward_ul
        + post_reverse_ul
        + post_template_ul,
        abs_tol=0.001,
    ):
        raise ValueError("Post-PCR component volumes do not sum to reaction volume")
    if not math.isclose(
        colony_reaction_ul,
        colony_master_mix_ul + colony_forward_ul + colony_reverse_ul + colony_water_ul,
        abs_tol=0.001,
    ):
        raise ValueError("colony-PCR component volumes do not sum to reaction volume")
    if not math.isclose(pca_bead_ul, pca_reaction_volume * bead_ratio, abs_tol=0.001):
        raise ValueError("PCA bead volume is inconsistent with manifest ratio")
    if not math.isclose(post_bead_ul, post_reaction_ul * bead_ratio, abs_tol=0.001):
        raise ValueError("Post-PCR bead volume is inconsistent with manifest ratio")
    if transformation_assembly_ul > competent_cells_ul * max_assembly_product_fraction:
        raise ValueError(
            "ClonExpress II product exceeds the C505 competent-cell volume limit"
        )
    flanking = (parameter_manifest.get("design") or {}).get("flanking_primers") or {}
    if (
        post_params.get("primer_working_source")
        != "first_and_last_oligo_working_solutions"
        or forward_primer_name != flanking.get("forward_name")
        or reverse_primer_name != flanking.get("reverse_name")
        or not math.isclose(
            post_primer_concentration_um, working_concentration_um, abs_tol=1e-9
        )
        or not math.isclose(
            colony_primer_concentration_um,
            working_concentration_um,
            abs_tol=1e-9,
        )
    ):
        raise ValueError("F/R working solutions are not bound to first/last oligos")
    vector_selection = vector_binding.get("selection") or {}
    for field in (
        "marker_gene",
        "antibiotic",
        "working_plate_concentration_ug_ml",
        "confirmation_status",
        "confirmation_basis",
    ):
        if selection_params.get(field) != vector_selection.get(field):
            raise ValueError(f"selection parameter does not bind vector artifact: {field}")
    antibiotic = str(selection_params.get("antibiotic") or "")
    marker_gene = str(selection_params.get("marker_gene") or "")
    plate_antibiotic_concentration = number(
        selection_params, "working_plate_concentration_ug_ml"
    )
    linearization = vector_binding.get("linearization") or {}
    linearized_vector_length_bp = int(
        linearization.get("linearized_length_bp") or 0
    )
    if (
        linearization.get("confirmation_step_id") != "S0-VECTOR"
        or linearization.get("ready_confirmation_required") is not True
        or not vector_binding.get("homology_junction_artifact")
        or not (vector_binding.get("homology_arms") or {}).get("left")
        or not (vector_binding.get("homology_arms") or {}).get("right")
        or linearized_vector_length_bp <= 0
        or (
            primerize_schema_version == "primerize_pca.v2"
            and (
                target_scope != "expected_post_pcr_insert"
                or post_pcr_insert_length_bp != gene_length
            )
        )
        or (
            primerize_schema_version == "primerize_pca.v1"
            and post_pcr_insert_length_bp <= gene_length
        )
    ):
        raise ValueError("vector linearization/homology gate is missing")
    correction_artifacts = [
        artifact
        for artifact in parameter_manifest.get("source_artifacts") or []
        if artifact.get("role") == "error_correction_plan"
    ]
    if len(correction_artifacts) != 1 or not correction_artifacts[0].get("sha256"):
        raise ValueError("exactly one hash-bound error-correction decision is required")
    correction_artifact = correction_artifacts[0]

    correction_reagent_rows = ""
    correction_critical_row = (
        "| Error correction | Not required; rounds=0 |"
    )
    correction_water_usage = ""
    correction_phase_section = f"""## Phase 4-6: Not performed (error_correction=false)
Work area: not applicable.
Estimated duration: 0 min.
Phase objective: preserve the fixed expert Phase map and explicitly audit the skipped branch.

- The approved path does not perform mismatch correction; `recommended=false` and `rounds=0`.
- Decision artifact: `{correction_artifact['path']}`; SHA-256: `{correction_artifact['sha256']}`.
- Phase 7 uses **Tube#PCACLEAN** directly. Do not add slow-annealing or T7E1 actions to this branch.
"""
    post_template_container = "Tube#PCACLEAN"
    post_template_description = "purified PCA product"
    correction_stop_row = ""
    correction_dynamic_rows = ""
    correction_qc_row = ""
    pcr_tube_use = "PCA, Post-PCR, and colony PCR"
    thermocycler_correction_capability = ""
    correction_residual_risk_section = ""

    if correction_enabled:
        if correction_review["residual_risk_review_required"]:
            correction_residual_risk_section = f"""## Required Stage 1 residual-risk acceptance
Work area: review gate; no bench action is authorized by this section.
Estimated duration: expert decision required before Phase 4.

- Risk-assessed correction rounds: **{correction_review['assessed_rounds']}**.
- Executable reviewed rounds in this SOP: **{correction_review['executable_rounds']}**.
- Additional rounds not executed: **{correction_review['additional_rounds_not_executed']}**.
- Explicit residual-risk acceptance required: **yes**.
- Review question: {correction_review['review_question']}
- Do not start Phase 4 unless the Stage 1 reviewer explicitly accepts this residual construct-fidelity risk. If it is not accepted, stop for an expert-defined and separately reviewed multi-round cleanup/re-amplification workflow.

"""
        expected_strings = {
            "protocol_schema": "t7e1_correction_protocol.v1",
            "repeat_cycle_status": "not_required",
            "pca_product_concentration_measurement": "Qubit_or_equivalent_fluorometer",
            "pca_product_volume_formula": "min(600 / C_PCA, 23)",
            "insufficient_mass_policy": "use_all_available_up_to_23_ul_and_record_actual_mass",
            "slow_anneal_buffer_name": "T7 10x Reaction Buffer",
            "digest_buffer_name": "T7 10x Reaction Buffer",
            "enzyme_name": "T7 Endonuclease I",
            "enzyme_addition_order": "last",
            "post_pcr_template_source": "error_corrected_product",
        }
        for field, expected in expected_strings.items():
            if correction_params.get(field) != expected:
                raise ValueError(
                    f"error_correction.{field} differs from the reviewed one-round protocol"
                )
        if correction_params.get("rounds") != 1:
            raise ValueError("error_correction protocol rounds must equal one")
        target_dna_ng = number(correction_params, "target_dna_ng")
        max_pca_product_ul = number(correction_params, "max_pca_product_ul")
        slow_reaction_ul = number(correction_params, "slow_anneal_reaction_ul")
        slow_buffer_ul = number(correction_params, "slow_anneal_buffer_ul")
        slow_initial_c = number(
            correction_params, "slow_anneal_initial_temperature_c"
        )
        slow_initial_sec = int(
            number(correction_params, "slow_anneal_initial_seconds")
        )
        slow_cool_c = number(correction_params, "slow_anneal_cool_temperature_c")
        slow_cool_sec = int(number(correction_params, "slow_anneal_cool_seconds"))
        slow_reanneal_c = number(
            correction_params, "slow_anneal_reanneal_temperature_c"
        )
        slow_reanneal_sec = int(
            number(correction_params, "slow_anneal_reanneal_seconds")
        )
        slow_hold_c = number(correction_params, "slow_anneal_hold_temperature_c")
        digest_reaction_ul = number(correction_params, "digest_reaction_ul")
        digest_buffer_ul = number(correction_params, "digest_buffer_ul")
        digest_water_ul = number(correction_params, "digest_water_ul")
        digest_sa_product_ul = number(
            correction_params, "digest_slow_anneal_product_ul"
        )
        enzyme_concentration = number(
            correction_params, "enzyme_concentration_u_per_ul"
        )
        enzyme_ul = number(correction_params, "enzyme_ul")
        digest_c = number(correction_params, "digest_temperature_c")
        digest_sec = int(number(correction_params, "digest_seconds"))
        inactivation_c = number(correction_params, "inactivation_temperature_c")
        inactivation_sec = int(number(correction_params, "inactivation_seconds"))
        digest_hold_c = number(correction_params, "digest_hold_temperature_c")
        if not math.isclose(
            digest_buffer_ul + digest_water_ul + digest_sa_product_ul + enzyme_ul,
            digest_reaction_ul,
            abs_tol=0.001,
        ):
            raise ValueError(
                "T7E1 digest components do not sum to the reviewed reaction volume"
            )
        correction_reagent_rows = f"""| T7 10x Reaction Buffer | Thaw on ice and mix | Slow annealing {slow_buffer_ul:g} μL; T7E1 digest {digest_buffer_ul:g} μL |
| T7 Endonuclease I ({enzyme_concentration:g} U/μL) | Keep on ice; add last | {enzyme_ul:g} μL for one reviewed correction round |"""
        correction_critical_row = (
            f"| Error correction | One T7E1 round; target {target_dna_ng:g} ng; "
            f"decision artifact `{correction_artifact['path']}` ({correction_artifact['sha256']}) |"
        )
        correction_water_usage = (
            f"; Slow annealing to {slow_reaction_ul:g} μL; T7E1 digest {digest_water_ul:g} μL"
        )
        correction_phase_section = f"""{correction_residual_risk_section}## Phase 4: Quantify the purified PCA product
Work area: post-PCR product-handling area.
Estimated duration: 10-15 min.
Phase objective: record the concentration that determines the one-round slow-annealing input.

### S4-1 Measure the purified PCA-product concentration
- Measure **Tube#PCACLEAN** with a Qubit or equivalent fluorometer and record `C_PCA` in ng/μL. Stop if no valid concentration is available.

### S4-2 Calculate and record the PCA-product input
- Calculate `X = {target_dna_ng:g} ÷ C_PCA` μL. If X ≤ {max_pca_product_ul:g} μL, use X μL. If X exceeds {max_pca_product_ul:g} μL, use all {max_pca_product_ul:g} μL and record the actual DNA mass; do not report {target_dna_ng:g} ng when less material is available.

## Phase 5: Slow annealing
Work area: post-PCR product-handling area.
Estimated duration: 25-30 min.
Phase objective: form heteroduplexes for the reviewed one-round T7E1 mismatch-cleavage step.

### S5-1 Prepare the slow-annealing reaction
- Place **Tube#SA-MIX** on ice. Add {slow_buffer_ul:g} μL T7 10x Reaction Buffer, the recorded X μL from **Tube#PCACLEAN**, and Nuclease-free water to {slow_reaction_ul:g} μL in that order.
- Record the water volume as `{slow_reaction_ul:g} - {slow_buffer_ul:g} - X` μL. Mix by gentle finger flicking and short-spin for {short_spin_sec} sec.

### S5-2 Run the slow-annealing program
- Place **Tube#SA-MIX** in the thermocycler and run: {slow_initial_c:g}°C for {slow_initial_sec} sec; {slow_cool_c:g}°C for {slow_cool_sec} sec; {slow_reanneal_c:g}°C for {slow_reanneal_sec} sec; hold at {slow_hold_c:g}°C.
- Proceed directly to Phase 6 after the program. Keep the reaction at {slow_hold_c:g}°C during any brief delay.

## Phase 6: One-round T7E1 mismatch cleavage
Work area: post-PCR product-handling area.
Estimated duration: 40-45 min.
Phase objective: perform the single hash-bound correction round; no second round is authorized by this SOP.

### S6-1 Prepare the T7E1 digest
- Place **Tube#EC-MIX** on ice. Add {digest_buffer_ul:g} μL T7 10x Reaction Buffer, {digest_water_ul:g} μL Nuclease-free water, and {digest_sa_product_ul:g} μL from **Tube#SA-MIX** in that order.
- Add {enzyme_ul:g} μL T7 Endonuclease I ({enzyme_concentration:g} U/μL) last, for a final volume of {digest_reaction_ul:g} μL. Mix by gentle finger flicking and short-spin for {short_spin_sec} sec.

### S6-2 Run and stop the T7E1 digest
- Incubate **Tube#EC-MIX** at {digest_c:g}°C for {digest_sec} sec, then at {inactivation_c:g}°C for {inactivation_sec} sec, and hold at {digest_hold_c:g}°C.
- Optional stop point: store **Tube#EC-MIX** at -20°C for no more than one week. Phase 7 uses this error-corrected product directly as the Post-PCR template.
- Decision artifact: `{correction_artifact['path']}`; SHA-256: `{correction_artifact['sha256']}`; `recommended=true`, `rounds=1`.
"""
        post_template_container = "Tube#EC-MIX"
        post_template_description = "error-corrected product"
        correction_stop_row = (
            "| After Phase 6 | **Tube#EC-MIX** | -20°C for no more than one week | Optional stop point |"
        )
        correction_dynamic_rows = f"""| C_PCA | Qubit reading from Tube#PCACLEAN | ____ ng/μL | ____ |
| Slow-annealing product volume X | {target_dna_ng:g} ÷ C_PCA; cap at {max_pca_product_ul:g} μL | ____ | ____ μL |
| Slow-annealing make-up water | {slow_reaction_ul:g} - {slow_buffer_ul:g} - X | ____ | ____ μL |"""
        correction_qc_row = (
            f"| T7E1-corrected product | One reviewed round completed; "
            f"{digest_reaction_ul:g} μL mass balance and enzyme-last order recorded | "
            "Stop and reconcile the correction record before Post-PCR |"
        )
        pcr_tube_use = "PCA, slow annealing, T7E1 correction, Post-PCR, and colony PCR"
        thermocycler_correction_capability = (
            f", {slow_initial_c:g}°C, {slow_cool_c:g}°C, {slow_reanneal_c:g}°C, "
            f"{digest_c:g}°C, and {inactivation_c:g}°C"
        )

    oligo_steps = _oligo_pool_steps(
        oligo_count,
        total_volume_ul=pool_total,
        source_concentration_um=source_concentration_um,
        working_concentration_um=working_concentration_um,
        working_solution_volume_per_oligo_ul=working_solution_volume_per_oligo_ul,
        stock_input_per_oligo_ul=stock_input_per_oligo_ul,
        working_dilution_water_per_oligo_ul=working_dilution_water_per_oligo_ul,
        working_solution_remaining_per_oligo_ul=working_solution_remaining_per_oligo_ul,
        aliquot_per_oligo_ul=aliquot_per_oligo_ul,
        target_concentration_um=target_concentration_um,
        per_oligo_final_concentration_um=per_oligo_final_concentration_um,
        working_aliquot_ul=working_aliquot_ul,
        remaining_storage_volume_ul=remaining_storage_volume_ul,
        stock_reconstitution_ul_per_label_nmole=stock_reconstitution_ul_per_label_nmole,
        pool_container_working_capacity_ul=pool_container_working_capacity_ul,
        storage_temperature_c=pool_storage_c,
        short_spin_seconds=short_spin_sec,
        pool_flick_count=pool_flick_count,
        pool_mix_count=pool_mix_count,
        pool_mix_volume_ul=pool_mix_volume_ul,
        pool_mix_pipette=pool_mix_pipette,
    )
    containers = _container_table(
        oligo_count,
        correction_enabled=correction_enabled,
        source_concentration_um=source_concentration_um,
        working_concentration_um=working_concentration_um,
        target_concentration_um=target_concentration_um,
        forward_primer_name=forward_primer_name,
        reverse_primer_name=reverse_primer_name,
    )
    temp_table = _temp_table(protocol_temps)
    cycle_text = _cycle_text(protocol_cycles)
    snapshot_json_writer, snapshot_sha256_writer = _semantic_snapshot_contract()
    parameter_snapshot_json = snapshot_json_writer(parameter_manifest)
    parameter_snapshot_sha256 = snapshot_sha256_writer(parameter_manifest)

    sop = f"""# {gene_name} PCA Manual SOP

> Source protocol: {protocol_name}
> Parameter semantic snapshot: {parameter_snapshot_sha256}
> Objective: assemble {oligo_count} oligos into the {gene_name} PCA target and clone its biological core insert into {vector_name} with the Vazyme ClonExpress II One Step Cloning Kit (C112).
> Sample count: one target gene; sample ID: {_slug(gene_name)}

## 0. Prerequisites

### 0.1 Critical parameters

| Parameter | Value |
|---|---|
| Gene name | {gene_name} |
| Biological core insert | {core_insert_length_bp} bp / {core_insert_checksum} |
| Physical PCA assembly target | {gene_length} bp / {design_binding.get('assembly_target_checksum')} ({target_scope}) |
| Oligo count | {oligo_count} oligos |
| Vector | {vector_name} |
| Vector length | {vector_length} bp |
| Vector sequence SHA-256 | {vector_binding['sequence_sha256']} |
| Linearized sequence SHA-256 / length | {vector_binding['linearized_sequence_sha256']} / {linearization['linearized_length_bp']} bp |
| Linearization method / site | {linearization['method']} / {linearization['site_label']} |
| Left / right homology arm | {vector_binding['homology_arms']['left']['sequence']} / {vector_binding['homology_arms']['right']['sequence']} |
| Final assembled construct | Linearized vector + biological core insert (homology overlaps merged); {vector_binding['assembled_construct']['length_bp']} bp / {vector_binding['assembled_construct']['sequence_sha256']} |
| Selection marker | {marker_gene} / {antibiotic} {plate_antibiotic_concentration:g} μg/mL |
| PCA reaction volume | {pca_reaction_volume:g} μL |
| PCA cycle count | {pca_cycles} cycles |
| PCA annealing temperature | {pca_annealing_c:g}°C |
| PCA extension at {pca_extension_c:g}°C | {extension_sec} sec |
| Total prepared Oligo Pool volume | {pool_total:g} μL |
{correction_critical_row}
| Colony-PCR annealing temperature | {colony_annealing_c}°C |
| Colony-PCR extension at {colony_extension_c:g}°C | {colony_extension_sec} sec |

### 0.2 Reagents

| Reagent | Working state | Amount used in this SOP |
|---|---|---|
| Dry oligo or {source_concentration_um:g} μM stock | Confirm or reconstitute each tube manually at S1-2 | Prepare {working_solution_volume_per_oligo_ul:g} μL of a {working_concentration_um:g} μM working solution for each oligo, then transfer {aliquot_per_oligo_ul:g} μL into the Pool |
| Vazyme 2× Phanta Flash Master Mix (P510, non-dye) | Thaw and mix on ice | PCA {pca_master_mix_ul:g} μL; Post-PCR {post_master_mix_ul:g} μL |
| Nuclease-free water | Room temperature or on ice | PCA {pca_water_ul:g} μL; Post-PCR {post_water_ul:g} μL{correction_water_usage}; variable ClonExpress II make-up volume |
{correction_reagent_rows}
| MGI MGIEasy DNA Clean Beads (1000005278, 8 mL) | Equilibrate at room temperature for {bead_equilibrate_min} min | PCA {pca_bead_ul:g} μL; Post-PCR {post_bead_ul:g} μL |
| {ethanol_percent:g}% ethanol | Prepare fresh | {wash_volume_ul:g} μL per wash, {wash_count} washes |
| 5× CE II Buffer | Thaw on ice | {gibson_buffer_ul:g} μL |
| Exnase II | Keep on ice throughout | {gibson_enzyme_ul:g} μL |
| Linearized {vector_name} vector | Keep on ice after manual identity, integrity, and concentration confirmation at S0-VECTOR | Variable volume X μL |
| Vazyme Fast-T1 Chemically Competent Cell (C505) | Thaw on ice | {competent_cells_ul:g} μL; mix manually by gentle finger flicking only |
| Vazyme 2× Rapid Taq Master Mix (P222) | Thaw on ice | {colony_master_mix_ul:g} μL per confirmed colony or control reaction |
| Primer F / Primer R | Tube#OLIGO001-WORK / Tube#OLIGO{oligo_count:03d}-WORK | Post-PCR at {post_primer_concentration_um:g} μM: {post_forward_ul:g}/{post_reverse_ul:g} μL; colony PCR at {colony_primer_concentration_um:g} μM: {colony_forward_ul:g}/{colony_reverse_ul:g} μL |
| Selection plate | {antibiotic} {plate_antibiotic_concentration:g} μg/mL | marker={marker_gene}; verify before plating |

### 0.3 Consumables

| Consumable | Specification | Use |
|---|---|---|
| Low-binding PCR tubes | 0.2 mL | {pcr_tube_use} |
| Low-binding microcentrifuge tubes | 1.5 mL | Oligo Pool, bead cleanup, and ClonExpress II assembly |
| Filter tips | P10/P20/P200/P1000 | All liquid transfers |
| Magnetic rack | Compatible with 1.5 mL tubes | Bead separation |
| LB agar plate | {antibiotic} {plate_antibiotic_concentration:g} μg/mL | Transformation plating; marker={marker_gene} |

### 0.4 Equipment

| Equipment | Setting or capability |
|---|---|
| Thermocycler | Supports {pca_initial_c:g}°C, {pca_annealing_c:g}°C, {pca_extension_c:g}°C, {colony_initial_c:g}°C, {colony_annealing_c:g}°C, and {pca_hold_c:g}°C{thermocycler_correction_capability} |
| Microcentrifuge | {short_spin_sec} sec short spins and routine centrifugation |
| Vortex mixer | Low-speed bead resuspension |
| Magnetic rack | 1.5 mL tubes |
| Heat block or water bath | {gibson_incubation_c:g}°C and {heat_shock_c:g}°C |
| Temperature-controlled shaker | {recovery_c:g}°C at {recovery_rpm} rpm |
| Qubit or equivalent fluorometer | Quantification of PCA product and insert |

### 0.5 Container definitions

{containers}

---

### S0-VECTOR Manually confirm the linearized vector (manual-only hard gate)
- This SOP does not linearize the vector. Confirm that the existing linearized {vector_name} uses {linearization['method']} at {linearization['site_label']}, has a linearized length of {linearization['linearized_length_bp']} bp, and has sequence SHA-256={vector_binding['linearized_sequence_sha256']}.
- Complete integrity QC, manually confirm the vector identity, and measure and record C_vector. Stop if any item is unconfirmed or differs from vector-junction artifact `{vector_binding['homology_junction_artifact']['path']}` ({vector_binding['homology_junction_artifact']['sha256']}).

## Phase 1: Oligo Pool preparation
Work area: clean pre-PCR reagent-preparation area.
Estimated duration: 45-60 min.
Phase objective: prepare a {working_concentration_um:g} μM working solution from each manually confirmed {source_concentration_um:g} μM stock, then prepare an equimolar Pool at aggregate total oligo concentration={target_concentration_um:g} μM.

{oligo_steps}

## Phase 2: PCA amplification
Work area: clean pre-PCR reagent-preparation area.
Estimated duration: 15 min setup plus 75 min PCR.
Phase objective: perform the initial primer-free PCA assembly from the Oligo Pool.

### S2-1 Prepare the PCA reaction
- Place **Tube#PCARXN** on ice. Add {pca_master_mix_ul:g} μL Vazyme 2× Phanta Flash Master Mix (P510, non-dye), {pca_water_ul:g} μL ddH2O or Nuclease-free water, and {pca_pool_input_ul:g} μL Oligo Pool in that order.
- Fit a new tip after each reagent and add the Oligo Pool last.
- Pipette-mix {pca_mix_count} times with a P20 tip, {pca_mix_volume_ul:g} μL per cycle, at medium speed. Short-spin for {short_spin_sec} sec.

### S2-2 Run the PCA PCR program
- Place **Tube#PCARXN** in the thermocycler and run: {pca_initial_c:g}°C for {pca_initial_sec} sec; {pca_denaturation_c:g}°C for {pca_denaturation_sec} sec, {pca_annealing_c:g}°C for {pca_annealing_sec} sec, and {pca_extension_c:g}°C for {extension_sec} sec, for {pca_cycles} cycles; {pca_final_c:g}°C for {pca_final_sec} sec; hold at {pca_hold_c:g}°C.
- Return **Tube#PCARXN** to ice when the program finishes.
- No-stop point: proceed directly to Phase 3 after PCR. Keep the reaction at {pca_hold_c:g}°C during any brief delay.

## Phase 3: PCA product bead cleanup
Work area: post-PCR product-handling area.
Estimated duration: 35-45 min.
Phase objective: remove short fragments and reaction components to obtain purified PCA product.

### S3-1 Equilibrate beads and bind DNA
- Equilibrate MGI MGIEasy DNA Clean Beads (1000005278, 8 mL) at room temperature for {bead_equilibrate_min} min, then vortex for {bead_vortex_sec} sec until uniformly suspended.
- Add {pca_bead_ul:g} μL beads to **Tube#PCARXN**. Pipette-mix {bead_mix_count} times with a P200 tip, {bead_mix_volume_ul:g} μL per cycle, at medium speed.
- Incubate at room temperature for {bead_binding_min} min.

### S3-2 Magnetically separate and wash
- Place **Tube#PCARXN** on the magnetic rack for {bead_magnet_min} min, until the liquid is clear.
- Keep the tube on the magnetic rack and discard the supernatant.
- Add {wash_volume_ul:g} μL {ethanol_percent:g}% ethanol, wait {wash_wait_sec} sec, and discard it. Perform {wash_count} washes in total.
- Air-dry with the cap open for {dry_min}-{dry_max} min, confirming that no visible droplets remain on the beads.

### S3-3 Elute and collect
- Remove **Tube#PCARXN** from the magnetic rack and add {pca_elution_ul:g} μL Nuclease-free water.
- Pipette-mix {bead_mix_count} times with a P200 tip, {pca_elution_mix_volume_ul:g} μL per cycle, at medium speed. Incubate at room temperature for {elution_incubation_min} min.
- Return the tube to the magnetic rack for {bead_magnet_min} min, then transfer {pca_recovery_ul:g} μL eluate into **Tube#PCACLEAN**.
- Optional stop point: store **Tube#PCACLEAN** at {product_storage_c:g}°C for no more than {product_storage_days} days.

{correction_phase_section}

## Phase 7: Post-PCR amplification
Work area: clean pre-PCR reagent-preparation area.
Estimated duration: 15 min setup plus 75 min PCR.
Phase objective: amplify the {post_template_description} with the outer primers.

### S7-1 Prepare the Post-PCR reaction
- Place **Tube#POSTPCR** on ice. Add {post_master_mix_ul:g} μL Vazyme 2× Phanta Flash Master Mix (P510, non-dye), {post_water_ul:g} μL Nuclease-free water, {post_forward_ul:g} μL Primer F ({forward_primer_name}, **Tube#OLIGO001-WORK**), and {post_reverse_ul:g} μL Primer R ({reverse_primer_name}, **Tube#OLIGO{oligo_count:03d}-WORK**) in that order.
- Add {post_template_ul:g} μL from **{post_template_container}** last.
- Pipette-mix {post_mix_count} times with a P20 tip, {post_mix_volume_ul:g} μL per cycle, at medium speed. Short-spin for {short_spin_sec} sec.

### S7-2 Run the Post-PCR program
- Place **Tube#POSTPCR** in the thermocycler and run: {pca_initial_c:g}°C for {pca_initial_sec} sec; {pca_denaturation_c:g}°C for {pca_denaturation_sec} sec, {pca_annealing_c:g}°C for {pca_annealing_sec} sec, and {pca_extension_c:g}°C for {extension_sec} sec, for {pca_cycles} cycles; {pca_final_c:g}°C for {pca_final_sec} sec; hold at {pca_hold_c:g}°C.
- Return **Tube#POSTPCR** to ice when the program finishes.

## Phase 8: Post-PCR product bead cleanup
Work area: post-PCR product-handling area.
Estimated duration: 35-45 min.
Phase objective: purify the Post-PCR product to obtain the ClonExpress II insert.

### S8-1 Bind the product to beads
- Add {post_bead_ul:g} μL MGI MGIEasy DNA Clean Beads (1000005278, 8 mL) to **Tube#POSTPCR**.
- Pipette-mix {bead_mix_count} times with a P200 tip, {bead_mix_volume_ul:g} μL per cycle, at medium speed. Incubate at room temperature for {bead_binding_min} min.

### S8-2 Magnetically separate and wash
- Place **Tube#POSTPCR** on the magnetic rack for {bead_magnet_min} min, until the liquid is clear.
- Keep the tube on the magnetic rack and discard the supernatant.
- Add {wash_volume_ul:g} μL {ethanol_percent:g}% ethanol, wait {wash_wait_sec} sec, and discard it. Perform {wash_count} washes in total.
- Air-dry with the cap open for {dry_min}-{dry_max} min.

### S8-3 Elute and collect
- Remove **Tube#POSTPCR** from the magnetic rack and add {post_elution_ul:g} μL Nuclease-free water.
- Pipette-mix {bead_mix_count} times with a P200 tip, {post_elution_mix_volume_ul:g} μL per cycle, at medium speed. Incubate at room temperature for {elution_incubation_min} min.
- Return the tube to the magnetic rack for {bead_magnet_min} min, then transfer {post_recovery_ul:g} μL eluate into **Tube#POSTCLEAN**.
- Optional stop point: store **Tube#POSTCLEAN** at {product_storage_c:g}°C for no more than {product_storage_days} days.

## Phase 9: Vazyme ClonExpress II assembly (C112)
Work area: DNA-assembly area.
Estimated duration: 15 min setup plus 30 min reaction.
Phase objective: clone the Post-PCR insert into {vector_name}.

The linearized-vector identity, integrity, and measured concentration must already
have been confirmed at S0-VECTOR before Phase 1. Stop here if that confirmation is
no longer current or if the material no longer matches its recorded binding.

### S9-1 Calculate vector and insert volumes
- Measure the linearized-vector concentration C_vector and calculate X = {vector_target_mass_ng:g} ÷ C_vector in μL ({vector_target_pmol:g} pmol × {linearized_vector_length_bp} bp linearized backbone × {mass_factor:g}).
- Measure C_insert in **Tube#POSTCLEAN** and calculate Y = {insert_target_mass_ng:g} ÷ C_insert in μL ({insert_target_pmol:g} pmol × {post_pcr_insert_length_bp} bp, including both homology arms, × {mass_factor:g}).
- Calculate the Nuclease-free water volume as Vwater = {gibson_available_ul:g} - X - Y μL.

### S9-2 Prepare the ClonExpress II reaction
- Place **Tube#ASSEMBLY** on ice. Add {gibson_buffer_ul:g} μL 5× CE II Buffer, X μL linearized vector, Y μL from **Tube#POSTCLEAN**, and Vwater μL Nuclease-free water in that order.
- Add {gibson_enzyme_ul:g} μL Exnase II last, for a final reaction volume of {gibson_reaction_ul:g} μL.
- Pipette-mix {gibson_mix_count} times with a P20 tip, {gibson_mix_volume_ul:g} μL per cycle, at low speed. Short-spin for {short_spin_sec} sec.

### S9-3 Run the ClonExpress II reaction
- Place **Tube#ASSEMBLY** in a {gibson_incubation_c:g}°C heat block and incubate for {gibson_incubation_min} min.
- After the reaction, cool **Tube#ASSEMBLY** on ice for {assembly_ice_cooling_min} min and complete transformation within {assembly_transformation_deadline_min} min after the reaction ends.
- No-stop point: freezing after the ClonExpress II reaction is not recommended; transform immediately whenever possible.

## Phase 10: Competent-cell transformation
Work area: cell-handling area.
Estimated duration: 120 min plus overnight incubation.
Phase objective: transform the ClonExpress II product into Vazyme Fast-T1 Chemically Competent Cell (C505).

### S10-1 Add the ClonExpress II product
- Thaw **Tube#COMPETENT** on ice.
- Add {transformation_assembly_ul:g} μL from **Tube#ASSEMBLY** to {competent_cells_ul:g} μL Vazyme Fast-T1 Chemically Competent Cell (C505).
- **Manual only:** close the cap and mix only by gently finger-flicking the tube. Do not vortex and do not use a pipette to mix. Incubate on ice for {transformation_ice_min} min.

### S10-2 Heat-shock and recover
- Heat-shock **Tube#COMPETENT** in a {heat_shock_c:g}°C water bath for {heat_shock_sec} sec.
- Return the tube to ice immediately for {post_shock_ice_min} min.
- Add {recovery_medium_ul:g} μL antibiotic-free LB broth and recover at {recovery_c:g}°C and {recovery_rpm} rpm for {recovery_min} min.

### S10-3 Plate the transformation
- Spread {plate_volume_ul:g} μL recovered culture on an LB agar plate containing {antibiotic} at {plate_antibiotic_concentration:g} μg/mL (vector marker={marker_gene}).
- Incubate the plate inverted at {plate_incubation_c:g}°C for {plate_incubation_min_hours}-{plate_incubation_max_hours} h.
- Required hold: incubate the transformation plate overnight and begin colony PCR the following day.

## Phase 11: Colony PCR
Work area: clean pre-PCR reagent-preparation area.
Estimated duration: 45 min setup plus 80 min PCR.
Phase objective: screen candidate colonies only after the colony count and controls are manually confirmed. One target gene never implies screening only one colony.

### S11-0 Confirm screening count, controls, and dead volume (manual-only hard gate)
- After plate incubation, enter the number of colonies to screen as `N_colonies`; confirm the positive-control and negative-control materials; and confirm the master-mix dead-volume strategy. Do not create or execute dispensing actions before confirmation.
- Reaction-count formula: `N_colonies + positive_control + negative_control`. Dynamically instantiate containers and master mix for **Tube#COLPCR001...N**, **Tube#COLPCR-POS**, and **Tube#COLPCR-NEG**; never fix the count at one tube.

### S11-1 Prepare the colony-PCR reactions
- For each colony or control reaction confirmed at S11-0, add {colony_master_mix_ul:g} μL Vazyme 2× Rapid Taq Master Mix (P222), {colony_forward_ul:g} μL Primer F, {colony_reverse_ul:g} μL Primer R, and {colony_water_ul:g} μL Nuclease-free water, for a final volume of {colony_reaction_ul:g} μL per reaction.
- Pick each numbered colony with a sterile tip and gently pipette-mix it in its assigned dynamic container {colony_mix_count} times, {colony_mix_volume_ul:g} μL per cycle, at low speed. Add positive and negative controls according to the confirmed plan.

### S11-2 Run the colony-PCR program
- Place every colony and control reaction confirmed at S11-0 in the thermocycler and run: {colony_initial_c:g}°C for {colony_initial_sec} sec; {colony_denaturation_c:g}°C for {colony_denaturation_sec} sec, {colony_annealing_c}°C for {colony_annealing_sec} sec, and {colony_extension_c:g}°C for {colony_extension_sec} sec, for {colony_cycles} cycles; {colony_final_c:g}°C for {colony_final_sec} sec; hold at {colony_hold_c:g}°C.
- Evaluate PCR products by gel electrophoresis and submit positive clones for sequencing.

---

## Appendix A: Protocol temperature and cycle cross-check

{temp_table}

{cycle_text}

## Appendix B: Stop-point summary

| Location | Product | Storage condition | Classification |
|---|---|---|---|
| After Phase 1 | **Tube#OLIGOPOOL** | {pool_storage_c:g}°C | Optional stop point |
| After Phase 3 | **Tube#PCACLEAN** | {product_storage_c:g}°C for no more than {product_storage_days} days | Optional stop point |
{correction_stop_row}
| After Phase 8 | **Tube#POSTCLEAN** | {product_storage_c:g}°C for no more than {product_storage_days} days | Optional stop point |
| After Phase 9 | **Tube#ASSEMBLY** | Cool on ice for {assembly_ice_cooling_min} min; transform within {assembly_transformation_deadline_min} min after the reaction | No-stop point |
| After Phase 10 | Transformation plate | {plate_incubation_c:g}°C for {plate_incubation_min_hours}-{plate_incubation_max_hours} h | Required hold |

## Appendix C: Dynamic-parameter record

| Parameter | Formula | Measured value | Calculated result |
|---|---|---|---|
{correction_dynamic_rows}
| C_vector | Qubit reading | ____ ng/μL | ____ |
| ClonExpress II vector volume X | {vector_target_mass_ng:g} ÷ C_vector | ____ | ____ μL |
| C_insert | Qubit reading | ____ ng/μL | ____ |
| ClonExpress II insert volume Y | {insert_target_mass_ng:g} ÷ C_insert | ____ | ____ μL |
| ClonExpress II make-up water Vwater | {gibson_available_ul:g} - X - Y | ____ | ____ μL |

## Appendix D: Quality control and exception handling

| Checkpoint | Acceptance criterion | Corrective action |
|---|---|---|
| Oligo Pool | No visible precipitate; recorded total volume {pool_total:g} μL | Thaw and mix again; if precipitate remains, centrifuge and retain the supernatant |
| PCA product | Detectable concentration and dominant gel band near {gene_length} bp | Adjust annealing temperature or cycle count and repeat PCA |
{correction_qc_row}
| Post-PCR product | Dominant band near {gene_length} bp | Recheck Primer F/R and template input |
| ClonExpress II transformation | Discrete colonies on the plate | Recheck vector linearization and the insert-to-vector molar ratio |
| Colony PCR | Positive band near {gene_length} bp | Screen additional colonies or repeat the transformation |

## Appendix E: Experimental-parameter semantic snapshot (machine validation)

`protocol_parameter_semantic_snapshot.v1`

```json
{parameter_snapshot_json}
```
"""
    return sop


def _build_review_payload(
    *,
    workflow_id: str,
    bundle_id: str,
    output_path: Path,
    context_handoff_path: Path,
    session_log_path: Path,
    expert_review_form_path: Path,
    rubric_json_path: Path,
    rubric_report_path: Path,
    validation_report_path: Path,
    gene_name: str,
    gene_length: int,
    oligo_count: int,
    sop_text: str,
    validation: dict[str, Any],
    protocol_path: Path,
    parameter_manifest_path: Path,
    correction_review: dict[str, Any],
) -> dict[str, Any]:
    manual_sop_artifact = _artifact(output_path, "manual_sop")
    validation_result = _validation_result(
        validation=validation,
        report_artifact=_artifact(validation_report_path, "validation_report"),
    )
    residual_disclosure = ""
    residual_question = correction_review.get("review_question")
    if correction_review.get("explicit_residual_risk_acceptance_required") is True:
        residual_disclosure = (
            " Error correction: "
            f"assessed={correction_review['assessed_rounds']}; "
            f"executable={correction_review['executable_rounds']}; "
            "additional_not_executed="
            f"{correction_review['additional_rounds_not_executed']}; "
            "explicit residual-risk acceptance required."
        )
    open_questions = [
        "At S1-2, record each physical oligo state/label nmol and either reconstitute or confirm the 100 uM stock; nominal order scale is not stock evidence.",
        "At S0-VECTOR, confirm the physical pre-linearized vector matches the hash-bound method/site and passes integrity QC; then record C_vector.",
        "Confirm the hash-bound selectable marker, antibiotic, and plate working concentration match the physical plates.",
        "Confirm the dynamic Qubit-derived ClonExpress II vector/insert/water volumes before execution.",
        "After plating, provide N_colonies, positive/negative controls, and the colony-PCR master-mix dead-volume policy at S11-0.",
    ]
    if isinstance(residual_question, str) and residual_question:
        open_questions.insert(0, residual_question)
    return {
        "schema_version": "code_design.manual_sop_review_payload.v1",
        "review_type": "sop_review",
        "workflow_id": workflow_id,
        "bundle_id": bundle_id,
        "requires_expert_review": True,
        "summary": (
            f"{gene_name} manual SOP ({gene_length} bp, {oligo_count} oligos) "
            "passed deterministic validation and requires independent expert review."
            f"{residual_disclosure}"
        ),
        "error_correction_review": correction_review,
        "manual_sop_artifact": manual_sop_artifact,
        "validation_results": [validation_result],
        "output_files": [
            manual_sop_artifact,
            _artifact(context_handoff_path, "context_handoff"),
            _artifact(expert_review_form_path, "expert_review_form"),
            _artifact(rubric_json_path, "rubric_json"),
            _artifact(rubric_report_path, "rubric_report"),
            _artifact(validation_report_path, "validation_report"),
            _artifact(protocol_path, "source_protocol"),
            _artifact(parameter_manifest_path, "protocol_parameter_manifest"),
        ],
        "open_questions": open_questions,
    }


def _validation_result(
    *,
    validation: dict[str, Any],
    report_artifact: dict[str, Any],
) -> dict[str, Any]:
    return {
        "name": "validate_manual_sop",
        "status": validation.get("status") or "error",
        "command": validation.get("command") or [],
        "exit_code": validation.get("exit_code"),
        "report_artifact": report_artifact,
        "summary": "Manual SOP validator result for Stage 1.",
        "findings": [],
    }


def _build_validation_report(
    *,
    workflow_id: str,
    bundle_id: str,
    output_path: Path,
    protocol_path: Path,
    validation: dict[str, Any],
    correction_review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    report = {
        "schema_version": "code_design.manual_sop_validation_report.v1",
        "workflow_id": workflow_id,
        "bundle_id": bundle_id,
        "stage": STAGE,
        "manual_sop": str(output_path),
        "source_protocol": str(protocol_path),
        "validator": validation,
        "status": validation.get("status"),
        "created_at": _utc_timestamp(),
    }
    if correction_review is not None:
        report["review_payload_alignment"] = {
            "status": "pass",
            "error_correction_review": correction_review,
        }
    return report


def _build_review_input_manifest(
    *,
    workflow_id: str,
    bundle_id: str,
    output_path: Path,
    context_handoff_path: Path,
    rubric_json_path: Path,
    rubric_report_path: Path,
    validation_report_path: Path,
    review_payload_path: Path,
    stage_bundle_manifest_path: Path,
    stage_bundle_manifest: dict[str, Any],
    source_protocol_path: Path | None = None,
    parameter_manifest_path: Path | None = None,
) -> dict[str, Any]:
    bundle_artifact = _stage_bundle_artifact(
        stage_bundle_manifest_path,
        stage_bundle_manifest,
    )
    reviewed_artifacts = [
        _artifact(output_path, "manual_sop"),
        _artifact(context_handoff_path, "context_handoff"),
    ]
    if source_protocol_path is not None:
        reviewed_artifacts.append(
            _artifact(source_protocol_path, "source_protocol")
        )
    if parameter_manifest_path is not None:
        reviewed_artifacts.append(
            _artifact(parameter_manifest_path, "protocol_parameter_manifest")
        )
    _, _, _, _, CodeDesignReviewInputContract = _contract_types()
    review_contract = CodeDesignReviewInputContract(
        workflow_id=workflow_id,
        stage=STAGE,
        reviewed_bundle_id=bundle_id,
        reviewed_bundle_artifact=bundle_artifact,
        reviewed_bundle_artifacts=reviewed_artifacts,
        rubric_artifacts=[
            _artifact(rubric_json_path, "rubric_json"),
            _artifact(rubric_report_path, "rubric_report"),
        ],
        validator_artifacts=[
            _artifact(validation_report_path, "validation_report"),
        ],
        review_payload_artifact=_artifact(
            review_payload_path,
            "review_payload",
        ),
    )
    manifest = review_contract.to_input_manifest().model_dump(mode="json")
    manifest["manifest_id"] = f"input_manifest_{bundle_id}_review"
    return manifest


def _build_stage_bundle_manifest(
    *,
    workflow_id: str,
    bundle_id: str,
    output_path: Path,
    context_handoff_path: Path,
    session_log_path: Path,
    expert_review_form_path: Path,
    rubric_json_path: Path,
    rubric_report_path: Path,
    validation_report_path: Path,
    review_payload_path: Path,
    review_payload: dict[str, Any],
    validation: dict[str, Any],
) -> dict[str, Any]:
    validation_result = _validation_result(
        validation=validation,
        report_artifact=_artifact(validation_report_path, "validation_report"),
    )
    artifacts = [
        _artifact(output_path, "manual_sop"),
        _artifact(context_handoff_path, "context_handoff"),
        _artifact(session_log_path, "session_log"),
        _artifact(expert_review_form_path, "expert_review_form"),
        _artifact(rubric_json_path, "rubric_json"),
        _artifact(rubric_report_path, "rubric_report"),
        _artifact(validation_report_path, "validation_report"),
        _artifact(review_payload_path, "review_payload"),
    ]
    return {
        "bundle_id": bundle_id,
        "schema_version": "code_design.artifact_bundle.v1",
        "workflow_id": workflow_id,
        "stage": STAGE,
        "kind": "stage_output",
        "revision": 1,
        "artifacts": artifacts,
        "output_manifest": {
            "manifest_id": f"output_manifest_{bundle_id}",
            "schema_version": "code_design.stage_output_manifest.v1",
            "workflow_id": workflow_id,
            "stage": STAGE,
            "run_kind": "build",
            "produced_artifacts": artifacts,
            "validation_results": [validation_result],
            "review_payload": review_payload,
            "created_at": _utc_timestamp(),
        },
        "frozen": True,
        "summary": review_payload["summary"],
        "created_at": _utc_timestamp(),
    }


def _build_stage1_handoff(
    *,
    gene_name: str,
    gene_length: int,
    oligo_count: int,
    protocol_path: Path,
    output_path: Path,
    parameter_manifest_path: Path,
    phase_count: int,
    validation: dict[str, Any],
) -> str:
    return f"""# context_handoff — Stage 1 protocol -> manual SOP

## Section 1.1 Input provenance

- Source protocol: `{protocol_path.name}`
- Protocol parameter manifest: `{parameter_manifest_path.name}` (`{_sha256_file(parameter_manifest_path)}`)
- Generated manual SOP: `{output_path.name}`
- Stage: `stage1_protocol_to_manual_sop`
- Generated at: `{_utc_timestamp()}`

## Section 1.2 Extracted parameters

| Parameter | Value | Source |
|---|---:|---|
| Gene name | {gene_name} | experiment_context / protocol |
| Physical PCA target length | {gene_length} bp | parameter manifest / protocol |
| Oligo count | {oligo_count} | experiment_context / protocol |
| Sample count | 1 | deterministic Stage 1 default |

## Section 1.3 Generated artifacts

- `{output_path.name}`: review candidate manual SOP with {phase_count} phases.
- `rubric_eval_L2.json`: machine-readable L2 gate summary.
- `rubric_eval_L2_report.md`: human-readable L2 review summary.
- `expert_review_form.md`: expert E-class review form.
- `session_log.md`: audit log; not prompt memory for downstream stages.

## Section 1.4 Parameter source map

| Downstream key | Value | Evidence |
|---|---|---|
| `gene_name` | {gene_name} | protocol/context |
| `gene_length_bp` | {gene_length} | protocol/context |
| `oligo_count` | {oligo_count} | protocol/context |
| `manual_sop_file` | {output_path.name} | generated artifact |

## Section 1.5 Stop points and manual-only decisions

- Oligo Pool can stop at -20°C after pooling.
- PCA/Post-PCR products require Qubit or gel quality checks before downstream use.
- Transformation and colony picking remain manual decisions unless later hardware support is explicitly added.

## Section 1.6 Open expert questions

- Confirm whether any protocol-specific reagent brand constraints require stricter thawing or mixing rules.
- Confirm acceptable timing window for bead drying and enzyme exposure if sample count increases.

## Section 1.7 Timing safety analysis

| Risk area | Stage 1 handling | Downstream instruction |
|---|---|---|
| Enzyme exposure | Enzymes added last and kept cold | Preserve in device SOP and code |
| Magnetic beads | Avoid drying; keep explicit wait/check steps | Preserve engage/disengage and wash timing |
| Multi-sample waiting | Current generated SOP is single target; expansion requires S01 wait recalculation | Recalculate before batching |

Validation status: `{validation.get("status")}`.

Stage boundary: this bundle is pending independent `sop_review`; no device SOP
or AlphaTool generation is authorized by this handoff.
"""


def _build_stage1_session_log(
    *,
    protocol_path: Path,
    output_path: Path,
    validation: dict[str, Any],
) -> str:
    return f"""# session_log — Stage 1 protocol -> manual SOP

- timestamp: `{_utc_timestamp()}`
- input_protocol: `{protocol_path.name}`
- generated_manual_sop: `{output_path.name}`
- validator_status: `{validation.get("status")}`
- validator_exit_code: `{validation.get("exit_code")}`

## Actions

1. Parsed protocol and experiment_context for gene parameters.
2. Generated deterministic manual SOP with explicit containers, phases, stop points, and dynamic parameter tables.
3. Ran `validate_manual_sop.py`; productized Stage 1 does not permit skipping validation.
4. Wrote L2 rubric summary, context handoff, expert review form, and this audit log.

## Notes

- This log is audit evidence. Downstream artifact-only runs should read `context_handoff.md` and declared artifacts, not this full log, unless their manifest explicitly lists it.
"""


def _build_stage1_rubric_eval(
    *,
    validation: dict[str, Any],
    output_path: Path,
) -> dict[str, Any]:
    status = validation.get("status")
    passed = status == "pass"
    criteria = [
        "G2-A1 Phase structure",
        "G2-A2 numbered operations",
        "G2-A3 banned vague language",
        "P2-A1 parameter extraction",
        "P2-A2 PCR coverage",
        "P2-A3 sample expansion",
        "P2-A4 container IDs",
    ]
    return {
        "schema_version": "code_design.rubric_eval_L2.v1",
        "rubric": "L2",
        "stage": "stage1_protocol_to_manual_sop",
        "status": "pass" if passed else "fail",
        "score_nr": 100 if passed else 0,
        "gate_pass": passed,
        "criteria": [
            {
                "criterion_id": item.split()[0],
                "title": item,
                "status": "pass" if passed else "needs_review",
                "evidence": [str(output_path), validation.get("stdout") or ""],
            }
            for item in criteria
        ],
        "validator": {
            "status": validation.get("status"),
            "exit_code": validation.get("exit_code"),
            "command": validation.get("command", []),
        },
    }


def _build_stage1_rubric_report(rubric_eval: dict[str, Any]) -> str:
    rows = "\n".join(
        f"| {item['criterion_id']} | {item['title']} | {item['status']} |"
        for item in rubric_eval["criteria"]
    )
    return f"""# rubric_eval_L2_report

Overall status: `{rubric_eval['status']}`

| Criterion | Title | Status |
|---|---|---|
{rows}
"""


def _build_expert_review_form(
    *,
    gene_name: str,
    output_path: Path,
) -> str:
    template_path = _resolve_template("expert_review_form.md")
    template = template_path.read_text(encoding="utf-8")
    prefill = f"""# Stage 1 expert review prefill

- Protocol shorthand: {gene_name}
- Manual SOP file: {output_path.name}
- Generated at: {_utc_timestamp()}
- Agent prefill: E1/E2 evidence is summarized in `rubric_eval_L2_report.md` and `context_handoff.md`; E3 remains expert-only.

---

"""
    return prefill + template


def main() -> None:
    parser = argparse.ArgumentParser(description="Compile protocol into manual SOP")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--protocol", default="")
    parser.add_argument("--context", default="")
    parser.add_argument("--output", default="")
    parser.add_argument("--skip-validation", action="store_true")
    parser.add_argument("--prepall-goal-draft", action="store_true")
    parser.add_argument("--target-device", default="prepall")
    parser.add_argument("--goal", default="")
    parser.add_argument("--sample-count", type=int, default=PREPALL_CASE_SAMPLE_COUNT)
    parser.add_argument("--consumables", default="")
    parser.add_argument("--prepall-modules", default="")
    parser.add_argument("--throughput", default="")
    parser.add_argument("--tip-strategy", default="")
    args = parser.parse_args()

    try:
        workspace = Path(args.workspace).resolve(strict=True)
    except FileNotFoundError:
        print(json.dumps({"status": "error", "error": "workspace not found"}, ensure_ascii=False))
        sys.exit(1)
    if not workspace.is_dir():
        print(json.dumps({"status": "error", "error": "workspace is not a directory"}, ensure_ascii=False))
        sys.exit(1)

    if args.prepall_goal_draft:
        print(
            json.dumps(
                {
                    "status": "requires_input",
                    "error": (
                        "PrepALL goal-draft/fixture paths are not part of the "
                        "productized Stage 1 chain."
                    ),
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)
    if args.skip_validation:
        print(
            json.dumps(
                {
                    "status": "failed",
                    "summary": "Stage 1 validation cannot be skipped in the productized chain.",
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    try:
        context_path, context = _find_context(workspace, args.context)
        protocol_path = _find_protocol(workspace, context, args.protocol)
    except (FileNotFoundError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)

    protocol_text = protocol_path.read_text(encoding="utf-8")
    if context.get("workflow_type") == "PCA_ASSEMBLY_V1":
        try:
            parameter_manifest_path, parameter_manifest = _load_ready_parameter_manifest(
                workspace,
                context,
                protocol_path,
            )
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            print(
                json.dumps(
                    {
                        "status": "requires_input",
                        "error": "Stage 1 requires a ready, hash-verified protocol parameter manifest.",
                        "details": str(exc),
                    },
                    ensure_ascii=False,
                )
            )
            sys.exit(1)
    else:
        parameter_manifest_path = None
        parameter_manifest = None

    if parameter_manifest is None or parameter_manifest_path is None:
        print(
            json.dumps(
                {
                    "status": "requires_input",
                    "error": (
                        "Unsupported Stage 1 workflow. Only PCA_ASSEMBLY_V1 with "
                        "a ready protocol_parameter_manifest.json is productized."
                    ),
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)
    sample_count = _context_sample_count(context) or args.sample_count
    # Retain the fixture only for the exact MGIEasy eight-sample case. Other
    # legacy PrepALL inputs use the LLM path rather than being rejected.
    if parameter_manifest is None and (
        _is_prepall_mgieasy_source(context, protocol_text)
        and sample_count == PREPALL_CASE_SAMPLE_COUNT
    ):
        workflow_id = str(
            context.get("workflow_id")
            or f"workflow_{workspace.name or PREPALL_CASE_PROTOCOL_SLUG}_source_bundle"
        )
        bundle_id = f"bundle_{workflow_id}_{PREPALL_CASE_PROTOCOL_SLUG}_stage1"
        protocol_context = context.get("protocol") or {}
        source_mode = str(
            protocol_context.get("source")
            or protocol_context.get("source_type")
            or "source_protocol"
        )
        provenance_file = str(protocol_context.get("provenance_file") or "")
        provenance_path = workspace / provenance_file if provenance_file else None
        provenance_note = (
            f"- provenance_file: `{provenance_file}`\n"
            if provenance_path and provenance_path.exists()
            else "- provenance_file: `not provided`\n"
        )
        result = _emit_prepall_case_stage1_bundle(
            workspace=workspace,
            context_path=context_path,
            context_seed=context,
            protocol_path=protocol_path,
            output_override=args.output,
            workflow_id=workflow_id,
            bundle_id=bundle_id,
            source_mode=source_mode,
            sample_count=sample_count,
            addendum=(
                provenance_note
                + "- build_policy: `source bundle first; examples are regression fixtures only`\n"
                + "- open_questions: kit/manual revision, sample type, barcode branch, and downstream PrepALL layout remain review-gated when not explicit.\n"
            ),
        )
        print(json.dumps(_attach_review_interaction(result), ensure_ascii=False, indent=2))
        return

    # Explicit lab-automation targets outside the exact fixture use the
    # device-independent LLM path. This prevents AlphaTool/AIO requests from
    # falling into gene assembly and preserves their downstream device metadata.
    if parameter_manifest is None and _target_device_is_lab_automation(context):
        sample_count = _context_sample_count(context) or args.sample_count
        workflow_id = str(
            context.get("workflow_id")
            or f"workflow_{workspace.name or 'prepall_llm'}_stage1"
        )
        bundle_id = f"bundle_{workflow_id}_{_slug(protocol_path.stem) or 'prepall'}_stage1"
        result = _emit_prepall_llm_stage1_bundle(
            workspace=workspace,
            context_path=context_path,
            context_seed=context,
            protocol_path=protocol_path,
            protocol_text=protocol_text,
            output_override=args.output,
            workflow_id=workflow_id,
            bundle_id=bundle_id,
            sample_count=sample_count,
            user_addendum="",
        )
        print(json.dumps(_attach_review_interaction(result), ensure_ascii=False, indent=2))
        # Map status → exit code (the case-backed and PCA paths already sys.exit(1) on
        # failure). Returning here always exited 0, so a validation-failing PrepALL LLM
        # draft (status "warn") let downstream treat the stage as done and run Stage 2
        # on a validation-failing SOP (fail-open).
        sys.exit(0 if result.get("status") in {"success", "skipped"} else 1)

    identity = parameter_manifest["identity"]
    design = parameter_manifest["design"]
    vector = parameter_manifest["vector"]
    gene_name = str(identity["gene_id"])
    gene_slug = str(identity["gene_slug"])
    gene_length = int(
        design.get("assembly_target_length_bp")
        or identity["sequence_length_bp"]
    )
    oligo_count = int(design["primer_count"])
    vector_name = str(vector["name"])
    vector_length = int(vector["length_bp"])
    workflow_id = str(parameter_manifest["workflow_id"])
    try:
        output_path = _workspace_output_file(
            workspace, args.output or f"{gene_slug}_manual_sop.md"
        )
    except (OSError, ValueError) as exc:
        print(
            json.dumps(
                {"status": "error", "error": str(exc)},
                ensure_ascii=False,
            )
        )
        sys.exit(1)
    bundle_id = f"bundle_{workflow_id}_{output_path.stem}"

    if oligo_count <= 0:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": "oligo_count missing or invalid",
                    "hint": "protocol-to-manual-sop requires oligo count from experiment_context.json or protocol markdown",
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    sop_text = _render_sop(
        gene_name=gene_name,
        gene_length=gene_length,
        oligo_count=oligo_count,
        vector_name=vector_name,
        vector_length=vector_length,
        protocol_name=protocol_path.name,
        protocol_temps=_extract_protocol_temps(protocol_text),
        protocol_cycles=_extract_protocol_cycles(protocol_text),
        parameter_manifest=parameter_manifest,
    )
    _write_text(output_path, sop_text)

    validation: dict[str, Any] = {
        "status": "pending",
        "command": [],
        "exit_code": None,
        "stdout": "",
        "stderr": "",
    }
    validator = _resolve_validator()
    cmd = [
        sys.executable,
        str(validator),
        str(output_path),
        str(protocol_path),
        str(parameter_manifest_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    validation = {
        "status": "pass" if proc.returncode == 0 else "fail",
        "command": cmd,
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }

    validation_passed = validation.get("status") == "pass"
    if not validation_passed:
        print(
            json.dumps(
                {
                    "status": "failed",
                    "summary": "manual SOP generated but validator failed",
                    "output_files": {
                        "manual_sop": str(output_path),
                        "experiment_context": str(context_path),
                    },
                    "gene_name": gene_name,
                    "gene_slug": gene_slug,
                    "gene_length_bp": gene_length,
                    "oligo_count": oligo_count,
                    "validation": validation,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        sys.exit(1)

    phase_count = len(re.findall(r"^##\s+Phase\s+\d+", sop_text, re.MULTILINE))
    manual_sop_context = {
        "file": output_path.name,
        "summary": (
            f"{gene_name} manual SOP candidate generated with {phase_count} phases; "
            "independent sop_review is required before downstream use."
        ),
        "validator": {
            "status": validation.get("status"),
            "exit_code": validation.get("exit_code"),
        },
        "source_protocol": protocol_path.name,
    }

    context_handoff_path = workspace / "context_handoff.md"
    session_log_path = workspace / "session_log.md"
    expert_review_form_path = workspace / "expert_review_form.md"
    rubric_json_path = workspace / "rubric_eval_L2.json"
    rubric_report_path = workspace / "rubric_eval_L2_report.md"
    validation_report_path = workspace / "manual_sop_validation_report.json"
    review_payload_path = workspace / "manual_sop_review_payload.json"
    review_input_manifest_path = workspace / "stage1_review_input_manifest.json"
    stage_bundle_manifest_path = workspace / "stage1_bundle_manifest.json"
    stage1_context_path = workspace / "stage1_context.json"
    rubric_eval = _build_stage1_rubric_eval(
        validation=validation,
        output_path=output_path,
    )
    _write_json(rubric_json_path, rubric_eval)
    _write_text(rubric_report_path, _build_stage1_rubric_report(rubric_eval))
    _write_json(
        validation_report_path,
        _build_validation_report(
            workflow_id=workflow_id,
            bundle_id=bundle_id,
            output_path=output_path,
            protocol_path=protocol_path,
            validation=validation,
            correction_review=_manual_sop_correction_review(parameter_manifest),
        ),
    )
    _write_text(
        context_handoff_path,
        _build_stage1_handoff(
            gene_name=gene_name,
            gene_length=gene_length,
            oligo_count=oligo_count,
            protocol_path=protocol_path,
            output_path=output_path,
            parameter_manifest_path=parameter_manifest_path,
            phase_count=phase_count,
            validation=validation,
        ),
    )
    _write_text(
        session_log_path,
        _build_stage1_session_log(
            protocol_path=protocol_path,
            output_path=output_path,
            validation=validation,
        ),
    )
    _write_text(
        expert_review_form_path,
        _build_expert_review_form(gene_name=gene_name, output_path=output_path),
    )

    manual_sop_context["review_artifacts"] = {
        "context_handoff": context_handoff_path.name,
        "session_log": session_log_path.name,
        "expert_review_form": expert_review_form_path.name,
        "rubric_eval_L2": rubric_json_path.name,
        "rubric_eval_L2_report": rubric_report_path.name,
        "manual_sop_validation_report": validation_report_path.name,
        "manual_sop_review_payload": review_payload_path.name,
        "review_input_manifest": review_input_manifest_path.name,
        "stage_bundle_manifest": stage_bundle_manifest_path.name,
        "stage1_context": stage1_context_path.name,
    }
    review_payload = _build_review_payload(
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        output_path=output_path,
        context_handoff_path=context_handoff_path,
        session_log_path=session_log_path,
        expert_review_form_path=expert_review_form_path,
        rubric_json_path=rubric_json_path,
        rubric_report_path=rubric_report_path,
        validation_report_path=validation_report_path,
        gene_name=gene_name,
        gene_length=gene_length,
        oligo_count=oligo_count,
        sop_text=sop_text,
        validation=validation,
        protocol_path=protocol_path,
        parameter_manifest_path=parameter_manifest_path,
        correction_review=_manual_sop_correction_review(parameter_manifest),
    )
    (
        ArtifactBundle,
        ManualSopReviewPayload,
        _,
        StageInputManifest,
        _,
    ) = _contract_types()
    validated_review_payload = ManualSopReviewPayload.model_validate(review_payload)
    validated_review_payload.assert_matches_parameter_manifest(parameter_manifest)
    review_payload = validated_review_payload.model_dump(mode="json")
    _write_json(review_payload_path, review_payload)
    stage_bundle_manifest = _build_stage_bundle_manifest(
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        output_path=output_path,
        context_handoff_path=context_handoff_path,
        session_log_path=session_log_path,
        expert_review_form_path=expert_review_form_path,
        rubric_json_path=rubric_json_path,
        rubric_report_path=rubric_report_path,
        validation_report_path=validation_report_path,
        review_payload_path=review_payload_path,
        review_payload=review_payload,
        validation=validation,
    )
    stage_bundle_manifest = ArtifactBundle.model_validate(
        stage_bundle_manifest
    ).model_dump(mode="json")
    stage_bundle_manifest_path = _write_content_addressed_stage_bundle(
        workspace=workspace,
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        bundle=stage_bundle_manifest,
    )
    manual_sop_context["review_artifacts"]["stage_bundle_manifest"] = (
        stage_bundle_manifest_path.relative_to(workspace).as_posix()
    )
    review_input_manifest = _build_review_input_manifest(
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        output_path=output_path,
        context_handoff_path=context_handoff_path,
        rubric_json_path=rubric_json_path,
        rubric_report_path=rubric_report_path,
        validation_report_path=validation_report_path,
        review_payload_path=review_payload_path,
        stage_bundle_manifest_path=stage_bundle_manifest_path,
        stage_bundle_manifest=stage_bundle_manifest,
        source_protocol_path=protocol_path,
        parameter_manifest_path=parameter_manifest_path,
    )
    review_input_manifest = StageInputManifest.model_validate(
        review_input_manifest
    ).model_dump(mode="json")
    _write_json(review_input_manifest_path, review_input_manifest)

    stage1_context = {
        "schema_version": "code_design.stage1_context.v1",
        "workflow_id": workflow_id,
        "bundle_id": bundle_id,
        "stage": "manual_sop_review_pending",
        "generated_by": "protocol-to-manual-sop",
        "source_experiment_context": {
            "file": context_path.name,
            "sha256": _sha256_file(context_path),
        },
        "source_protocol": {
            "file": protocol_path.name,
            "sha256": _sha256_file(protocol_path),
        },
        "parameter_manifest": {
            "file": parameter_manifest_path.name,
            "sha256": _sha256_file(parameter_manifest_path),
        },
        "manual_sop": manual_sop_context,
        "stage1_bundle": {
            "file": stage_bundle_manifest_path.relative_to(workspace).as_posix(),
            "sha256": _sha256_file(stage_bundle_manifest_path),
            "frozen": True,
        },
        "review_input_manifest": {
            "file": review_input_manifest_path.name,
            "sha256": _sha256_file(review_input_manifest_path),
        },
        "next_review": "sop_review",
        "next_skill": None,
        "blocking_condition": "approved Stage 1 ReviewResult is required",
    }
    _write_json(stage1_context_path, stage1_context)

    # The review payload intentionally contains scientific review content, not
    # the outer immutable bundle identity.  Expose the frozen path-plus-hash in
    # compiler stdout so the runtime evidence layer can attach it to the exact
    # review card.  A path alone is not sufficient to mint a ReviewResult.
    frozen_stage_bundle = _stage_bundle_artifact(
        stage_bundle_manifest_path,
        stage_bundle_manifest,
    )
    review_input_artifact = _artifact(
        review_input_manifest_path,
        "review_input_manifest",
    )

    result = {
        "status": "success",
        "summary": manual_sop_context["summary"],
        "output_files": {
            "manual_sop": str(output_path),
            "source_experiment_context": str(context_path),
            "stage1_context": str(stage1_context_path),
            "context_handoff": str(context_handoff_path),
            "session_log": str(session_log_path),
            "expert_review_form": str(expert_review_form_path),
            "rubric_eval_L2": str(rubric_json_path),
            "rubric_eval_L2_report": str(rubric_report_path),
            "manual_sop_validation_report": str(validation_report_path),
            "manual_sop_review_payload": str(review_payload_path),
            "review_input_manifest": str(review_input_manifest_path),
            "stage_bundle_manifest": str(stage_bundle_manifest_path),
        },
        "workflow_id": workflow_id,
        "bundle_id": bundle_id,
        "gene_name": gene_name,
        "gene_slug": gene_slug,
        "gene_length_bp": gene_length,
        "oligo_count": oligo_count,
        "validation": validation,
        "review_type": "sop_review",
        "review_status": "pending",
        "next_skill": None,
        "review_payload": review_payload,
        "stage_bundle": frozen_stage_bundle,
        "output_artifacts": [
            frozen_stage_bundle,
            review_input_artifact,
            _artifact(review_payload_path, "review_payload"),
            _artifact(validation_report_path, "validation_report"),
            _artifact(output_path, "manual_sop"),
        ],
    }
    print(json.dumps(_attach_review_interaction(result), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
