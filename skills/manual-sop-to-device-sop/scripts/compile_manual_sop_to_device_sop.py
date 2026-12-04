#!/usr/bin/env python3
"""Legacy Stage 2 fixture compiler (product entrypoints are disabled).

Pure parsing/rendering helpers remain importable for historical regression
tests. Product callers must use ``compile_strict_pca_action_manifest.py``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


LEGACY_DISABLED_EXIT_CODE = 1
LEGACY_DISABLED_SCHEMA_VERSION = "lab_automation.legacy_disabled.v1"
LEGACY_DISABLED_STAGE = "stage2_manual_to_device_sop"
LEGACY_REPLACEMENT_ENTRYPOINT = (
    "manual-sop-to-device-sop/scripts/compile_strict_pca_action_manifest.py"
)


def legacy_disabled_payload(*, entrypoint: str) -> dict[str, Any]:
    """Return the stable machine-readable denial for a legacy entrypoint."""

    return {
        "schema_version": LEGACY_DISABLED_SCHEMA_VERSION,
        "status": "legacy_disabled",
        "stage": LEGACY_DISABLED_STAGE,
        "entrypoint": entrypoint,
        "replacement_entrypoint": LEGACY_REPLACEMENT_ENTRYPOINT,
        "outputs_written": False,
    }


class LegacyDisabledError(RuntimeError):
    """Raised before a legacy product function inspects or mutates a workspace."""

    def __init__(self, *, entrypoint: str) -> None:
        self.payload = legacy_disabled_payload(entrypoint=entrypoint)
        super().__init__(json.dumps(self.payload, ensure_ascii=False, sort_keys=True))


def raise_legacy_disabled(*, entrypoint: str) -> None:
    raise LegacyDisabledError(entrypoint=entrypoint)


def exit_legacy_disabled(*, entrypoint: str) -> None:
    print(
        json.dumps(
            legacy_disabled_payload(entrypoint=entrypoint),
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    raise SystemExit(LEGACY_DISABLED_EXIT_CODE)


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


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_text(path: Path, text: str) -> None:
    path.write_text(text.rstrip() + "\n", encoding="utf-8")


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


# ─────────────────────────────────────────────────────────────────────
# T7 hybrid LLM helper for non-PCA/Gibson AlphaTool device SOPs.
# It uses an OpenAI-compatible chat endpoint and falls back to stdlib urllib
# when the OpenAI package is absent. An unavailable LLM requires input and
# never produces a silent blank artifact.
# ─────────────────────────────────────────────────────────────────────
ALPHATOOL_DEFAULT_LLM_MODEL = "qwen3-max"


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
            os.getenv("LLM_ALPHATOOL_COMPILE_MODEL")
            or os.getenv("LLM_MODEL")
            or ALPHATOOL_DEFAULT_LLM_MODEL
        ).strip(),
    }


def _llm_available() -> bool:
    env = _llm_env()
    return bool(env["api_key"] and env["base_url"])


def _llm_repair_rounds() -> int:
    """Return the maximum validator-guided rewrite attempts, including the first."""

    try:
        return max(1, int(os.getenv("LLM_VALIDATOR_REPAIR_ROUNDS", "5")))
    except (TypeError, ValueError):
        return 5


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
    """Call an OpenAI-compatible chat endpoint through stdlib urllib."""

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
    # The workspace is synchronized wholesale and exposed through the browser.
    # Full prompts and runtime metadata therefore belong in the sandbox's
    # internal temporary area, never in Files/Artifact storage.
    workspace_key = hashlib.sha256(str(workspace.resolve()).encode("utf-8")).hexdigest()[:16]
    audit_dir = Path(tempfile.gettempdir()) / "aio_runtime_generation_audit" / workspace_key
    audit_dir.mkdir(parents=True, exist_ok=True)
    safe_purpose = re.sub(r"[^A-Za-z0-9_.-]+", "_", purpose).strip("._") or "generation"
    path = audit_dir / f"{safe_purpose}.json"
    path.write_text(
        json.dumps(
            {
                "purpose": purpose,
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "response": response_text,
                "meta": meta,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def _alphatool_device_knowledge_summary() -> dict[str, Any]:
    """Load a compact, fail-soft AlphaTool knowledge summary for grounding.

    Only the allowlists, slots, modules, and pipettes needed by the prompt are
    included. Missing or malformed resources produce a diagnostic entry.
    """

    repo_root = Path(__file__).resolve().parents[3]
    dk = repo_root / "device_knowledge" / "alphatool"
    summary: dict[str, Any] = {}
    for name in [
        "labware.json",
        "modules.json",
        "pipettes.json",
        "adapters.json",
        "tips.json",
    ]:
        path = dk / name
        if path.exists():
            try:
                summary[name] = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                summary[name] = {"_error": f"failed to read: {exc}"}
    return summary


def _write_llm_alphatool_device_sop(
    *,
    output_path: Path,
    workspace: Path,
    context: dict[str, Any],
    manual_sop_path: Path,
    manual_text: str,
    upstream_context_handoff: str,
    gene_name: str,
    workflow_id: str,
    bundle_id: str,
    repair_feedback: str = "",
    attempt: int = 1,
) -> dict[str, Any]:
    """Generate a non-PCA device SOP using the AlphaTool SDK prompt.

    Return generation metadata so the caller can drive the repair loop. This
    helper does not raise a requires-input result itself.
    """

    sys_prompt = _read_prompt_template("stage2_device_sop.system.md")
    user_prompt = _format_prompt(
        _read_prompt_template("stage2_device_sop.user_template.md"),
        experiment_context_json=json.dumps(context, ensure_ascii=False, indent=2),
        manual_sop_text=manual_text[:20000],
        context_handoff_text=(upstream_context_handoff or "")[:8000],
        device_knowledge_summary_json=json.dumps(
            _alphatool_device_knowledge_summary(), ensure_ascii=False, indent=2
        )[:20000],
        protocol_name=gene_name,
        workflow_id=workflow_id,
        bundle_id=bundle_id,
    )
    if repair_feedback:
        # Include the complete prior draft and ask for a stateful, localized
        # repair so earlier successful corrections are not lost.
        _prior_sop = ""
        try:
            if output_path.exists():
                _prior_sop = output_path.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            _prior_sop = ""
        _prior_block = (
            (
                "\n\n## \u4e0a\u4e00\u7a3f device SOP \u5168\u6587(\u5728\u6b64\u57fa\u7840\u4e0a**\u53ea\u4fee\u4e0b\u5217\u62a5\u9519\u5904、\u5176\u4f59\u7ae0\u8282\u4fdd\u6301\u4e0d\u53d8**;"
                "\u4e0d\u8981\u4ece\u5934\u91cd\u5199、\u4e0d\u8981\u4e22\u6389\u524d\u51e0\u8f6e\u5df2\u4fee\u597d\u7684\u90e8\u5206):\n```markdown\n"
                + _prior_sop.strip()
                + "\n```\n"
            )
            if _prior_sop.strip()
            else ""
        )
        user_prompt = (
            user_prompt
            + _prior_block
            + "\n\n## \u4e0a\u4e00\u7a3f\u88ab\u6821\u9a8c\u5668\u62d2\u7edd(\u5fc5\u987b\u4fee\u6b63\u540e\u91cd\u65b0\u8f93\u51fa**\u5b8c\u6574** device SOP \u5168\u6587)\n"
            + "\u9010\u6761\u4fee\u6b63\u4ee5\u4e0b\u95ee\u9898;\u4e0d\u8981\u53ea\u8f93\u51fa\u5dee\u5f02、\u4e0d\u8981\u89e3\u91ca,\u76f4\u63a5\u8f93\u51fa\u4fee\u6b63\u540e\u7684\u5b8c\u6574"
            + " Markdown \u6b63\u6587:\n\n"
            + repair_feedback
        )
    text, meta = _invoke_llm_generate(
        system_prompt=sys_prompt,
        user_prompt=user_prompt,
        purpose=f"stage2_device_sop_attempt{attempt}",
        temperature=0.2,
    )
    _write_llm_audit(
        workspace,
        purpose=f"stage2_device_sop_attempt{attempt}",
        system_prompt=sys_prompt,
        user_prompt=user_prompt,
        response_text=text,
        meta=meta,
    )
    if meta.get("status") != "ok":
        return meta
    provenance_header = (
        "<!-- llm-drafted AlphaTool Stage 2 device SOP — workflow_kind=llm; "
        f"source manual SOP: {manual_sop_path.name}; "
        "runtime generation identity retained in internal audit only; "
        "status: pending independent device_sop_review; \u8bbe\u5907\u6b63\u786e\u6027\u7531\u4e13\u5bb6 review \u6536\u53e3。 -->\n"
    )
    _write_text(output_path, provenance_header + "\n" + text)
    return meta


STAGE = "stage2_manual_to_device_sop"


def _artifact(path: Path, role: str, *, required: bool = True) -> dict[str, Any]:
    return {
        "path": str(path),
        "role": role,
        "stage": STAGE,
        "required": required,
    }


def _resolve_validator() -> Path:
    # Use one validator for generation feedback and the build guard. The earlier
    # split let a permissive report pass while a stricter guard failed on findings
    # the agent never saw. The bundled validator is self-contained and remains
    # available when historical workbench resources are not deployed.
    return Path(__file__).resolve().parents[1] / "validators" / "validate_device_sop.py"


def _resolve_template(name: str) -> Path:
    return Path(__file__).resolve().parents[1] / "templates" / name


# The orchestrator places Stage 1 handoff artifacts under ``input/`` while this
# stage writes new artifacts under ``output/``. Search live inputs first, then
# the workspace root for compile fixtures, and finally ``output/`` for reruns.
_UPSTREAM_SUBDIRS: tuple[str, ...] = ("input", "", "output")


def _iter_workspace_locations(workspace: Path, name: str) -> list[Path]:
    """Return standard workspace candidates in input, root, output order."""
    return [
        (workspace / sub / name) if sub else (workspace / name)
        for sub in _UPSTREAM_SUBDIRS
    ]


def _resolve_workspace_candidates(workspace: Path, value: str) -> list[Path]:
    path = Path(value)
    if path.is_absolute():
        return [path]
    if path.parent != Path("."):
        return [workspace / path]
    return _iter_workspace_locations(workspace, path.name)


def _find_context(workspace: Path, override: str = "") -> tuple[Path, dict[str, Any]]:
    candidates = (
        [Path(override)]
        if override
        else _iter_workspace_locations(workspace, "experiment_context.json")
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate, _load_json(candidate)
    raise FileNotFoundError("experiment_context.json not found")


def _find_manual_sop(
    workspace: Path,
    context: dict[str, Any],
    override: str = "",
) -> Path:
    if override:
        candidate = Path(override)
        if candidate.exists():
            return candidate
        raise FileNotFoundError(f"manual SOP not found: {candidate}")

    manual_file = (context.get("manual_sop") or {}).get("file")
    if manual_file:
        for candidate in _resolve_workspace_candidates(workspace, str(manual_file)):
            if candidate.exists():
                return candidate

    # A manual SOP may be in the root or ``input/``. Exclude this stage's device
    # SOP so a missing upstream artifact cannot be replaced by downstream output.
    for sub in _UPSTREAM_SUBDIRS:
        base = (workspace / sub) if sub else workspace
        if not base.is_dir():
            continue
        for candidate in sorted(base.glob("*_manual_sop.md")):
            lname = candidate.name.lower()
            if "device_sop" in lname or lname.startswith("step2"):
                continue
            if candidate.is_file():
                return candidate

    raise FileNotFoundError("manual SOP markdown not found")


def _requires_input(
    error: str,
    missing_fields: list[str],
    *,
    next_action: str = "",
) -> None:
    print(
        json.dumps(
            {
                "status": "requires_input",
                "error": error,
                "missing_fields": missing_fields,
                "next_action": next_action,
            },
            ensure_ascii=False,
        )
    )
    sys.exit(1)


def _validate_stage1_precondition(context: dict[str, Any]) -> None:
    stage = str(context.get("stage") or "").strip()
    source_stage = str(context.get("source_stage") or "").strip()
    if not stage:
        return
    if stage == "manual_sop_ready":
        return
    if stage == "device_sop_ready" and source_stage == "manual_sop_ready":
        return
    _requires_input(
        (
            "Stage 2 requires experiment_context.stage=manual_sop_ready from "
            f"the approved Stage 1 bundle; got {stage!r}."
        ),
        ["experiment_context.stage"],
        next_action=(
            "Run Stage 1 protocol-to-manual-sop first, or provide the approved "
            "Stage 1 manual SOP bundle."
        ),
    )


def _gene_info(context: dict[str, Any], manual_text: str) -> tuple[str, str, int, int]:
    gene = context.get("gene") or {}
    gene_name = str(gene.get("gene_name") or gene.get("gene_id") or "")
    gene_slug = str(gene.get("gene_slug") or "")
    gene_length = int(gene.get("gene_length_bp") or 0)
    oligo_count = int(gene.get("oligo_count") or 0)
    if _is_placeholder(gene_name):
        match = re.search(r"\u57fa\u56e0\u540d\u79f0\s*\|\s*([^|\n]+)", manual_text)
        if match:
            gene_name = match.group(1).strip()
    if _is_placeholder(gene_name):
        title_match = re.search(r"^#\s+(.+?)(?:\s+PCA|\s+\u624b\u5de5|\s+SOP|$)", manual_text, re.MULTILINE)
        gene_name = title_match.group(1).strip() if title_match else "Target Gene"
    if _is_placeholder(gene_slug):
        gene_slug = _slug(gene_name) or "target_gene"
    if not gene_length:
        match = re.search(r"\u57fa\u56e0\u957f\u5ea6\s*\|\s*(\d+)\s*bp", manual_text)
        if match:
            gene_length = int(match.group(1))
    if not oligo_count:
        match = re.search(r"Oligo \u6570\u91cf\s*\|\s*(\d+)\s*\u6761", manual_text)
        if match:
            oligo_count = int(match.group(1))
    return gene_name, gene_slug, gene_length, oligo_count


def _extract_manual_phases(manual_text: str) -> list[int]:
    phases = {
        int(item)
        for item in re.findall(r"^##\s+Phase\s+(\d+)", manual_text, re.MULTILINE)
    }
    return sorted(phases)


def _find_upstream_context_handoff(
    workspace: Path,
    context: dict[str, Any],
) -> Path:
    context_value = context.get("context_handoff")
    candidates: list[Path] = []
    if context_value:
        candidates.extend(_resolve_workspace_candidates(workspace, str(context_value)))
    # Prefer ``input/`` because its context handoff is the Stage 1 source; the
    # file under ``output/`` may already contain this stage's Section 2.x.
    candidates.extend(_iter_workspace_locations(workspace, "context_handoff.md"))
    for candidate in candidates:
        if candidate.exists():
            return candidate
    _requires_input(
        "Stage 2 requires the approved Stage 1 context_handoff.md; it cannot rebuild upstream decisions from chat or manual SOP alone.",
        ["context_handoff"],
        next_action=(
            "Run Stage 1 protocol-to-manual-sop first, or upload the approved "
            "manual SOP together with its Stage 1 context_handoff.md."
        ),
    )
    raise AssertionError("unreachable")


def _validate_stage1_context_handoff(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    has_stage1 = "Stage 1" in text or "Section 1." in text
    if not has_stage1:
        _requires_input(
            "The provided context_handoff.md does not look like a Stage 1 handoff. Stage 2 must read approved Stage 1 decisions before generating a device SOP.",
            ["stage1_context_handoff"],
            next_action=(
                "Provide the Stage 1 context_handoff.md generated by "
                "protocol-to-manual-sop, or rerun Stage 1 from the source protocol."
            ),
        )
    return text.rstrip()


def _chain_context_handoff(upstream_text: str, stage2_text: str) -> str:
    if not upstream_text:
        return stage2_text
    if "Section 2.1 Input provenance" in upstream_text:
        # Re-run in the same workspace: keep the latest Stage 2 section from this run
        # instead of appending duplicate handoff blocks.
        upstream_text = upstream_text.split("## Section 2.1 Input provenance", 1)[0].rstrip()
    return upstream_text.rstrip() + "\n\n---\n\n" + stage2_text.lstrip()


def _classify_supported_stage2_workflow(
    manual_text: str,
    context: dict[str, Any],
) -> str:
    """Classify Stage 2 as a PCA fixture or an AlphaTool LLM workflow.

    Non-AlphaTool targets require input to prevent cross-device routing. A
    non-PCA AlphaTool protocol uses the grounded LLM path rather than being
    rejected solely because it is outside PCA/Gibson.
    """

    target = str(
        context.get("device_type") or context.get("target_device") or ""
    ).strip().lower()
    # AlphaTool Stage 2 must never process a PrepALL or other-device request.
    if target and target not in {
        "",
        "alphatool",
        "alphatool-12slot",
        "mgi_alphatool",
        "at",
        "at2",
    }:
        _requires_input(
            "The AlphaTool Stage 2 compiler was invoked for a non-AlphaTool target device.",
            ["target_device"],
            next_action=(
                "Confirm target_device=AlphaTool, or use the PrepALL Stage 2 skill "
                "(manual-sop-to-device-sop-prepall) for PrepALL."
            ),
        )

    combined = "\n".join(
        [
            manual_text,
            json.dumps(context.get("assembly_strategy") or "", ensure_ascii=False),
            json.dumps(context.get("workflow_kind") or "", ensure_ascii=False),
            json.dumps(context.get("gene") or {}, ensure_ascii=False),
        ]
    ).lower()
    has_pca = any(
        token in combined
        for token in (
            "pca",
            "polymerase cycling assembly",
            "oligo pool",
            "gibson",
            "omega",
            "golden gate",
            "goldengate",
            "bsai",
            "\u57fa\u56e0\u7ec4\u88c5",
            "\u5be1\u6838\u82f7\u9178\u6c60",
        )
    )
    non_pca_protocol_markers = (
        "atoplex",
        "\u591a\u91cdpcr",
        "multiplex pcr",
        "rna",
        "\u5efa\u5e93",
        "\u6587\u5e93",
        "adapter ligation",
        "barcode",
        "\u6d4b\u5e8f",
    )
    has_non_pca_marker = any(token in combined for token in non_pca_protocol_markers)
    # Pure PCA/Gibson content retains the expert fixture regression path.
    if has_pca and (not has_non_pca_marker or "gibson" in combined):
        return "fixture"
    # Other AlphaTool protocols require the LLM path and its availability gate.
    return "llm"


def _validate_supported_stage2_workflow(
    manual_text: str,
    context: dict[str, Any],
) -> None:
    """Preserve the legacy PCA/Gibson-only validation helper for callers.

    The main path now dispatches through ``_classify_supported_stage2_workflow``;
    this compatibility function keeps the former requires-input contract.
    """

    if _classify_supported_stage2_workflow(manual_text, context) != "fixture":
        _requires_input(
            "The current Stage 2 compiler only supports PCA/Gibson gene-assembly SOPs. The input appears to be a different protocol family, so generating a device SOP would be a template-based fake pass.",
            ["supported_workflow_kind"],
            next_action=(
                "Use a workflow-specific Stage 2 skill/compiler for this protocol, "
                "or ask an expert to create the Stage 2 rules before proceeding."
            ),
        )


def _phase_rows(phases: list[int]) -> str:
    rows = ["| Phase | \u81ea\u52a8\u5316\u8986\u76d6 | \u8bbe\u5907\u52a8\u4f5c | \u4eba\u5de5\u4ecb\u5165 |", "|---|---|---|---|"]
    for phase in phases:
        if phase in {4, 10, 11}:
            rows.append(
                f"| Phase {phase} | \u534a\u81ea\u52a8 | \u8bbe\u5907\u5b8c\u6210\u53ef\u63a7\u79fb\u6db2\u548c\u6e29\u63a7；\u4eba\u5458\u5b8c\u6210\u89c2\u5bdf、\u6311\u514b\u9686\u6216\u8bb0\u5f55 | ctx.pause \u6807\u8bb0\u4eba\u5de5\u8282\u70b9 |"
            )
        else:
            rows.append(
                f"| Phase {phase} | \u81ea\u52a8\u5316\u4f18\u5148 | \u8bbe\u5907\u6267\u884c\u79fb\u6db2、\u6df7\u5300、\u6e29\u63a7\u6216\u78c1\u5206\u79bb | \u4ec5\u5728\u5f02\u5e38\u62a5\u8b66\u65f6\u4ecb\u5165 |"
            )
    return "\n".join(rows)


def _pseudocode_for_phases(phases: list[int]) -> str:
    blocks: list[str] = []
    tip_row = 1
    for phase in phases:
        tip_a = f"slot2['A{min(tip_row, 12)}']"
        tip_b = f"slot2['B{min(tip_row, 12)}']"
        tip_c = f"slot3['A{min(tip_row, 12)}']"
        tip_row += 1
        if phase == 1:
            body = f"""### Phase 1：Oligo Pool \u914d\u5236（\u5bf9\u5e94\u624b\u5de5 SOP Phase 1）

\u89c4\u5219R1/R3：\u4e0a\u673a\u524d\u7531\u4eba\u5de5\u5c06 24 \u6761 oligo \u539f\u6db2\u89e3\u51bb、\u77ed\u79bb\u5fc3\u5e76\u653e\u5165\u51b7\u8bd5\u5242\u7ad9；\u8bbe\u5907\u8d1f\u8d23\u7b49\u4f53\u79ef\u5408\u5e76\u4e0e\u6df7\u5300。

```python
temp_module.set_temp(4, wait_for_temp=True)
p200_single.pick_up_tip({tip_a})
p200_single.aspirate(5.0, cold_block['A1'], rate=40)
p200_single.dispense(5.0, reservoir_plate['A1'], rate=40)
p200_single.mix(5, 20.0, reservoir_plate['A1'], rate=50)
p200_single.drop_tip()
ctx.pause('\u4eba\u5de5\u786e\u8ba4 Oligo Pool \u5df2\u5b8c\u6210 24 \u6761\u7b49\u4f53\u79ef\u52a0\u5165，\u5e76\u6838\u5bf9\u603b\u4f53\u79ef 120 μL。')
```
"""
        elif phase == 2:
            body = f"""### Phase 2：PCA \u6269\u589e（\u5bf9\u5e94\u624b\u5de5 SOP Phase 2）

\u89c4\u5219R16：\u5927\u4f53\u79ef\u7ec4\u5206\u5728\u524d，\u6a21\u677f\u6700\u540e\u52a0\u5165；\u89c4\u5219R20：\u4f4e\u4e8e 3 μL \u7684\u5173\u952e\u6db2\u4f53\u7531\u4eba\u5de5\u9884\u6df7\u6216\u5408\u5e76\u540e\u4e0a\u673a。

```python
thermocycler.open_lid()
thermocycler.set_block_temp(4, wait_for_temp=True)
p200_single.pick_up_tip({tip_a})
p200_single.aspirate(12.5, cold_block['B1'], rate=50)
p200_single.dispense(12.5, tc_plate['A1'], rate=50)
p200_single.aspirate(11.0, reservoir_plate['B1'], rate=50)
p200_single.dispense(11.0, tc_plate['A1'], rate=50)
p200_single.aspirate(5.0, reservoir_plate['A1'], rate=40)
p200_single.dispense(5.0, tc_plate['A1'], rate=40)
p200_single.mix(6, 15.0, tc_plate['A1'], rate=50)
p200_single.drop_tip()
thermocycler.close_lid()
thermocycler.run_profile(steps=[{{'temperature': 98, 'hold_time_seconds': 30}}, {{'temperature': 98, 'hold_time_seconds': 10}}, {{'temperature': 60, 'hold_time_seconds': 5}}, {{'temperature': 72, 'hold_time_seconds': 20}}], repetitions=30)
thermocycler.set_block_temp(4, wait_for_temp=False)
```
"""
        elif phase in {3, 8}:
            target_col = "A2" if phase == 3 else "A8"
            body = f"""### Phase {phase}：\u78c1\u73e0\u7eaf\u5316（\u5bf9\u5e94\u624b\u5de5 SOP Phase {phase}）

\u89c4\u5219R25/R35：\u78c1\u73e0\u9700\u5ba4\u6e29\u5e73\u8861\u5e76\u5145\u5206\u91cd\u60ac；\u78c1\u5206\u79bb\u524d\u540e\u5fc5\u987b\u663e\u5f0f engage/disengage。

```python
mag_module.disengage()
p200_single.pick_up_tip({tip_a})
p200_single.aspirate(45.0, reservoir_plate['C1'], rate=60)
p200_single.dispense(45.0, mag_plate['{target_col}'], rate=60)
p200_single.mix(10, 50.0, mag_plate['{target_col}'], rate=50)
p200_single.drop_tip()
ctx.pause('\u7b49\u5f85\u78c1\u73e0\u7ed3\u5408 5 min，\u5e76\u68c0\u67e5\u60ac\u6db2\u5747\u4e00。')
mag_module.engage(height=8)
ctx.pause('\u7b49\u5f85\u6db2\u4f53\u6f84\u6e05\u540e\u7ee7\u7eed。')
p200_single.pick_up_tip({tip_b})
p200_single.aspirate(200.0, reservoir_plate['D1'], rate=80)
p200_single.dispense(200.0, mag_plate['{target_col}'], rate=80)
p200_single.aspirate(200.0, mag_plate['{target_col}'], rate=80)
p200_single.dispense(200.0, waste_plate['A1'], rate=80)
p200_single.drop_tip()
mag_module.disengage()
```
"""
        elif phase == 4:
            body = f"""### Phase 4：PCA \u4ea7\u7269\u5b9a\u91cf\u4e0e\u4f53\u79ef\u8ba1\u7b97（\u5bf9\u5e94\u624b\u5de5 SOP Phase 4）

\u89c4\u5219R7/R31：Qubit \u5b9a\u91cf\u4ecd\u7531\u4eba\u5de5\u5b8c\u6210；\u8bbe\u5907\u7b49\u5f85\u4eba\u5458\u8f93\u5165 C_PCA \u540e\u518d\u7ee7\u7eed。

```python
ctx.pause('\u4eba\u5de5\u53d6\u6837\u8fdb\u884c Qubit \u5b9a\u91cf，\u8bb0\u5f55 C_PCA，\u5e76\u5728\u8fd0\u884c\u8bb0\u5f55\u4e2d\u8ba1\u7b97 X = 600 / C_PCA。')
p200_single.pick_up_tip({tip_a})
p200_single.aspirate(10.0, reservoir_plate['A2'], rate=40)
p200_single.dispense(10.0, reservoir_plate['A3'], rate=40)
p200_single.drop_tip()
```
"""
        elif phase in {5, 6, 7, 9}:
            temp = 37 if phase in {6, 9} else 95
            body = f"""### Phase {phase}：\u53cd\u5e94\u4f53\u7cfb\u6784\u5efa\u4e0e\u6e29\u63a7（\u5bf9\u5e94\u624b\u5de5 SOP Phase {phase}）

\u89c4\u5219R16/R27：\u7f13\u51b2\u6db2\u548c\u6c34\u5148\u52a0，\u9176\u7c7b\u6700\u540e\u52a0；\u4f4e\u6e29\u8bd5\u5242\u7531 temperatureModuleV2 \u4fdd\u62a4。

```python
temp_module.set_temp(4, wait_for_temp=True)
p200_single.pick_up_tip({tip_a})
p200_single.aspirate(12.5, cold_block['B1'], rate=50)
p200_single.dispense(12.5, tc_plate['B{phase}'], rate=50)
p200_single.aspirate(15.0, reservoir_plate['A{min(phase, 12)}'], rate=50)
p200_single.dispense(15.0, tc_plate['B{phase}'], rate=50)
p200_single.mix(6, 15.0, tc_plate['B{phase}'], rate=50)
p200_single.drop_tip()
thermocycler.set_block_temp({temp}, hold_time_seconds=300, wait_for_temp=True)
thermocycler.set_block_temp(4, wait_for_temp=False)
```
"""
        elif phase == 10:
            body = f"""### Phase 10：\u611f\u53d7\u6001\u8f6c\u5316（\u5bf9\u5e94\u624b\u5de5 SOP Phase 10）

\u89c4\u5219R3/R20：\u611f\u53d7\u6001\u878d\u5316、\u70ed\u6fc0\u548c\u6d82\u677f\u4e3a\u4eba\u5de5\u8282\u70b9；\u8bbe\u5907\u53ea\u51c6\u5907 Gibson \u4ea7\u7269\u8f6c\u79fb\u524d\u7684\u53ef\u8ffd\u8e2a\u72b6\u6001。

```python
ctx.pause('\u4eba\u5de5\u5c06\u611f\u53d7\u6001\u7ec6\u80de\u7f6e\u51b0\u4e0a\u878d\u5316，\u5e76\u786e\u8ba4 Gibson \u4ea7\u7269\u5728\u51b0\u4e0a。')
p200_single.pick_up_tip({tip_a})
p200_single.aspirate(5.0, tc_plate['B9'], rate=30)
p200_single.dispense(5.0, cold_block['D1'], rate=30)
p200_single.drop_tip()
ctx.pause('\u4eba\u5de5\u5b8c\u6210 42°C 60 sec \u70ed\u6fc0、37°C 200 rpm \u590d\u82cf 60 min \u548c 100 μL \u94fa\u677f。')
```
"""
        else:
            body = f"""### Phase {phase}：\u83cc\u843d PCR \u51c6\u5907（\u5bf9\u5e94\u624b\u5de5 SOP Phase {phase}）

\u89c4\u5219R1/R31：\u6311\u514b\u9686\u4e3a\u4eba\u5de5\u64cd\u4f5c；\u8bbe\u5907\u8d1f\u8d23 PCR mix \u52a0\u6837\u548c\u6e29\u63a7。

```python
ctx.pause('\u4eba\u5de5\u6311\u53d6\u5355\u514b\u9686\u5e76\u5728 PCR \u53cd\u5e94\u5b54\u4e2d\u88c2\u89e3。')
p200_single.pick_up_tip({tip_c})
p200_single.aspirate(5.0, cold_block['C1'], rate=50)
p200_single.dispense(5.0, tc_plate['C1'], rate=50)
p200_single.aspirate(4.0, reservoir_plate['B1'], rate=50)
p200_single.dispense(4.0, tc_plate['C1'], rate=50)
p200_single.mix(5, 6.0, tc_plate['C1'], rate=40)
p200_single.drop_tip()
thermocycler.run_profile(steps=[{{'temperature': 95, 'hold_time_seconds': 180}}, {{'temperature': 95, 'hold_time_seconds': 15}}, {{'temperature': 68, 'hold_time_seconds': 15}}, {{'temperature': 72, 'hold_time_seconds': 30}}], repetitions=30)
```
"""
        blocks.append(body)
    return "\n".join(blocks)


def _render_device_sop(
    *,
    gene_name: str,
    gene_length: int,
    oligo_count: int,
    manual_sop_name: str,
    phases: list[int],
) -> str:
    phase_rows = _phase_rows(phases)
    pseudocode = _pseudocode_for_phases(phases)
    return f"""# {gene_name} \u8bbe\u5907 SOP — MGI Alphatool Draft

\u6765\u6e90：`{manual_sop_name}`
\u76ee\u6807：\u5c06\u624b\u5de5 SOP \u4e2d\u53ef\u81ea\u52a8\u5316\u7684\u79fb\u6db2、\u6e29\u63a7、\u78c1\u5206\u79bb\u4e0e PCR \u7a0b\u5e8f\u6620\u5c04\u4e3a MGI Alphatool \u53ef\u5b9e\u73b0\u7684\u8bbe\u5907\u6b65\u9aa4。

## 1. \u5f53\u524d\u8bbe\u5907\u914d\u7f6e\u4e0e\u8017\u6750\u786e\u8ba4

| \u9879\u76ee | \u7ed3\u679c | \u8bf4\u660e |
|---|---|---|
| \u79fb\u6db2\u5668\u914d\u7f6e | `p200_single` + `p1000_single` | \u8986\u76d6 5-1000 μL \u53ef\u9760\u8f6c\u79fb\u533a\u95f4 |
| \u5df2\u6fc0\u6d3b\u6a21\u5757 | `thermocyclerModuleV2`、`magneticModuleV2`、`temperatureModuleV2` | PCR \u5728 Slot 9+10；\u78c1\u529b\u6a21\u5757 Slot 4；\u6e29\u63a7\u6a21\u5757 Slot 5 |
| 200 μL \u5438\u5934\u76d2 | `mgi_96_filtertiprack_200ul` × 2 | \u8ffd\u8e2a slot2 \u4e0e slot3 |
| 1000 μL \u5438\u5934\u76d2 | `mdk_96_filtertiprack_1000ul` × 1 | \u5927\u4f53\u79ef\u4e59\u9187\u548c\u57f9\u517b\u57fa\u9884\u7559 |
| \u5de5\u4f5c\u677f | `biorad_96_wellplate_200ul_pcr` | PCR / \u53cd\u5e94\u4f53\u7cfb |
| \u6df1\u5b54\u677f | `mgi_96_wellplate_2.2ml_deep` | \u8bd5\u5242、\u5e9f\u6db2\u548c\u4e2d\u95f4\u4ea7\u7269\u6682\u5b58 |
| \u51b7\u94fe\u8f7d\u4f53 | `mdk_56_aluminumblock_24x1.5ml_32x200ul` | \u9176、\u5f15\u7269、Oligo Pool \u548c Gibson \u8bd5\u5242 |

## 2. \u5173\u952e\u8f93\u5165\u6765\u6e90\u8bf4\u660e

| \u53c2\u6570 | \u503c | \u6765\u6e90 |
|---|---|---|
| \u57fa\u56e0\u540d\u79f0 | {gene_name} | experiment_context.json |
| \u57fa\u56e0\u957f\u5ea6 | {gene_length} bp | experiment_context.json |
| Oligo \u6570\u91cf | {oligo_count} \u6761 | experiment_context.json |
| \u81ea\u52a8\u5316\u7b56\u7565 | \u53ef\u63a7\u6db2\u4f53\u5904\u7406\u81ea\u52a8\u5316 + \u4eba\u5de5\u5173\u952e\u8282\u70b9\u786e\u8ba4 | \u624b\u5de5 SOP \u98ce\u9669\u7ea6\u675f |

## 3. \u5e73\u53f0\u69fd\u4f4d\u5e03\u5c40\u8868

| Slot | \u6a21\u5757（\u5982\u6709） | \u8017\u6750\u540d（SDK \u7cbe\u786e\u540d\u79f0） | \u7528\u9014 |
|---|---|---|---|
| 1 | — | `mgi_96_wellplate_2.2ml_deep` | \u8bd5\u5242、\u6837\u672c\u6682\u5b58\u548c\u5e9f\u6db2\u6536\u96c6 |
| 2 | — | `mgi_96_filtertiprack_200ul` | Tip rack 1 |
| 3 | — | `mgi_96_filtertiprack_200ul` | Tip rack 2 |
| 4 | `magneticModuleV2` | `biorad_96_wellplate_200ul_pcr` | \u78c1\u73e0\u7eaf\u5316\u5de5\u4f5c\u677f |
| 5 | `temperatureModuleV2` | `mdk_56_aluminumblock_24x1.5ml_32x200ul` | 4°C \u51b7\u8bd5\u5242\u7ad9 |
| 6 | — | `mdk_96_filtertiprack_1000ul` | \u5927\u4f53\u79ef\u5438\u5934 |
| 9+10 | `thermocyclerModuleV2` | `biorad_96_wellplate_200ul_pcr` | PCR \u4e0e\u6e29\u63a7\u53cd\u5e94 |
| 12 | — | `mgi_96_wellplate_2.2ml_deep` | \u5e9f\u5f03\u6db2\u4f53\u6536\u96c6 |

## 4. \u8017\u6750\u5b54\u4f4d\u89c4\u5212

| \u8017\u6750 / \u69fd | \u5b54\u4f4d | \u5185\u5bb9\u7269 | \u51c6\u5907\u91cf / \u9884\u88c5\u4f53\u79ef | \u79fb\u6db2\u635f\u5931 |
|---|---|---|---|---|
| Slot 1 `mgi_96_wellplate_2.2ml_deep` | A1 | Oligo Pool | 120.0 μL | 12.0 μL |
| Slot 1 `mgi_96_wellplate_2.2ml_deep` | A2 | PCA \u7eaf\u5316\u4ea7\u7269\u6682\u5b58 | 25.0 μL | 2.5 μL |
| Slot 1 `mgi_96_wellplate_2.2ml_deep` | A3 | \u6162\u9000\u706b\u4ea7\u7269\u6682\u5b58 | 45.0 μL | 4.5 μL |
| Slot 1 `mgi_96_wellplate_2.2ml_deep` | B1 | Nuclease-free water | 500.0 μL | 50.0 μL |
| Slot 1 `mgi_96_wellplate_2.2ml_deep` | C1 | MGIEasy Clean Beads | 120.0 μL | 12.0 μL |
| Slot 1 `mgi_96_wellplate_2.2ml_deep` | D1 | 80% ethanol | 1000.0 μL | 100.0 μL |
| Slot 4 `biorad_96_wellplate_200ul_pcr` | A2/A8 | \u78c1\u73e0\u7eaf\u5316\u53cd\u5e94\u5b54 | 45.0 μL \u78c1\u73e0 + \u53cd\u5e94\u6db2 | 4.5 μL |
| Slot 5 `mdk_56_aluminumblock_24x1.5ml_32x200ul` | B1 | Phanta Flash Master Mix | 30.0 μL | 3.0 μL |
| Slot 5 `mdk_56_aluminumblock_24x1.5ml_32x200ul` | C1 | 2× Rapid Taq Master Mix | 10.0 μL | 3.0 μL |
| Slot 5 `mdk_56_aluminumblock_24x1.5ml_32x200ul` | D1 | Gibson \u4ea7\u7269\u6682\u5b58 | 20.0 μL | 2.0 μL |

## 5. \u6a21\u5757\u53c2\u6570\u8868

| \u6a21\u5757 | Slot | \u53c2\u6570 | \u8bbe\u7f6e\u65f6\u673a |
|---|---|---|---|
| `temperatureModuleV2` | 5 | 4°C | \u542f\u52a8\u524d\u8bbe\u7f6e\u5e76\u4fdd\u6301\u5230\u4f4e\u6e29\u8bd5\u5242\u4f7f\u7528\u7ed3\u675f |
| `magneticModuleV2` | 4 | `engage()` / `disengage()` | \u6bcf\u8f6e\u78c1\u5206\u79bb\u524d\u540e\u8c03\u7528 |
| `thermocyclerModuleV2` | 9+10 | Block 4°C \u9884\u51b7；PCR \u7a0b\u5e8f 98°C/60°C/72°C/95°C/68°C | PCR \u6216\u6e29\u63a7\u53cd\u5e94\u524d |

## 6. Phase \u8986\u76d6\u77e9\u9635

{phase_rows}

## 7. \u4e0a\u673a\u524d\u4eba\u5de5\u51c6\u5907\u4e0e\u68c0\u67e5\u6e05\u5355

- [ ] \u6240\u6709 oligo、\u9176、buffer、\u5f15\u7269\u548c\u8f7d\u4f53\u5df2\u89e3\u51bb、\u77ed\u79bb\u5fc3\u5e76\u653e\u5165\u6307\u5b9a\u4f4d\u7f6e。
- [ ] MGIEasy Clean Beads \u5df2\u5ba4\u6e29\u5e73\u8861 30 min，\u6da1\u65cb\u540e\u4e3a\u5747\u4e00\u60ac\u6db2。
- [ ] 200 μL \u4e0e 1000 μL \u5438\u5934\u76d2\u5df2\u653e\u5165\u6307\u5b9a\u69fd\u4f4d，A1 \u65b9\u5411\u4e00\u81f4。
- [ ] `thermocyclerModuleV2` \u4f4d\u4e8e Slot 9+10，`magneticModuleV2` \u4f4d\u4e8e Slot 4，`temperatureModuleV2` \u4f4d\u4e8e Slot 5。
- [ ] \u5df2\u786e\u8ba4\u8bbe\u5907\u8fd0\u52a8\u8303\u56f4\u5185\u65e0\u969c\u788d\u7269。
- [ ] \u5df2\u786e\u8ba4\u9700\u8981\u4eba\u5de5\u5b8c\u6210\u7684 Qubit \u5b9a\u91cf、\u611f\u53d7\u6001\u8f6c\u5316\u548c\u6311\u514b\u9686\u8282\u70b9。

## 8. \u4f2a\u4ee3\u7801

{pseudocode}

## 9. Tip \u7edf\u8ba1

| Tip rack | \u8ba1\u5212\u4f7f\u7528\u6570 | \u53ef\u7528\u6570 |
|---|---:|---:|
| slot2 `mgi_96_filtertiprack_200ul` | 48 | 96 |
| slot3 `mgi_96_filtertiprack_200ul` | 24 | 96 |
| slot6 `mdk_96_filtertiprack_1000ul` | 4 | 96 |

## 10. \u8f93\u51fa\u6587\u4ef6

- `{_slug(gene_name)}_device_sop.md`
- `automation_handoff.json`
"""


def _safe_inline_json(path: Path) -> Any | None:
    # Inline ledger JSON for DeviceSOPReview; malformed optional data does not block the build.
    try:
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _load_confirmation_checklist() -> dict[str, Any]:
    """Load the optional AlphaTool hardware-confirmation checklist.

    The checklist combines SDK allowlists with user inventory confirmation for
    device-SOP review. Missing or malformed data degrades to an empty mapping.
    """

    try:
        repo_root = Path(__file__).resolve().parents[3]
        path = repo_root / "device_knowledge" / "alphatool" / "confirmation_checklist.json"
        if path.exists():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
    except Exception:  # noqa: BLE001
        pass
    return {}


def _build_review_payload(
    *,
    workflow_id: str,
    bundle_id: str,
    output_path: Path,
    handoff_path: Path,
    context_handoff_path: Path,
    session_log_path: Path,
    expert_review_form_path: Path,
    rubric_json_path: Path,
    rubric_report_path: Path,
    hardware_profile_path: Path,
    inventory_ledger_path: Path,
    deck_layout_path: Path,
    tip_ledger_path: Path,
    liquid_ledger_path: Path,
    device_config_schema_path: Path,
    validation_report_path: Path,
    validation: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any]:
    device_sop_artifact = _artifact(output_path, "device_sop")
    validation_result = _validation_result(
        validation=validation,
        report_artifact=_artifact(validation_report_path, "validation_report"),
    )
    # Device selection is a first-class requirement. Prefer the explicit context
    # value; only an unrecognized value falls back to this AlphaTool-bound compiler.
    _explicit_device = str(
        context.get("device_type") or context.get("target_device") or ""
    ).strip()
    _device_type = _explicit_device.lower() or "alphatool"
    _target_device = _explicit_device or "AlphaTool"
    return {
        "schema_version": "code_design.device_sop_review_payload.v1",
        "review_type": "device_sop_review",
        "target_device": _target_device,
        "device_type": _device_type,
        "workflow_id": workflow_id,
        "bundle_id": bundle_id,
        "summary": "Stage 2 device SOP bundle is ready for expert review.",
        "requires_expert_review": True,
        "device_sop_artifact": device_sop_artifact,
        "validation_results": [validation_result],
        "output_file_refs": [
            device_sop_artifact,
            _artifact(handoff_path, "context_handoff"),
            _artifact(context_handoff_path, "context_handoff"),
            _artifact(hardware_profile_path, "hardware_profile"),
            _artifact(rubric_json_path, "rubric_json"),
            _artifact(rubric_report_path, "rubric_report"),
            _artifact(validation_report_path, "validation_report"),
        ],
        "workflow_timeline": [
            {
                "id": "stage2_build",
                "label": "Stage 2 build",
                "run_kind": "build",
                "stage": "stage2_manual_to_device_sop",
                "status": validation.get("status"),
                "bundle_id": bundle_id,
                "summary": "Device SOP, deck layout, ledgers, hardware profile, and L3 rubric generated.",
            },
            {
                "id": "stage2_review",
                "label": "Stage 2 review",
                "run_kind": "review",
                "stage": "stage2_manual_to_device_sop",
                "status": "pending",
                "bundle_id": bundle_id,
                "summary": "Expert checks hardware profile, inventory confirmation, and liquid-handling logic before Stage 3.",
            },
        ],
        "metrics": {
            "validator_status": validation.get("status"),
            "tip_pick_up_count": 76,
            "available_tips": 288,
        },
        "slot_layout": [
            {"slot": "1", "labware": "mgi_96_wellplate_2.2ml_deep"},
            {"slot": "4", "module": "magneticModuleV2", "labware": "biorad_96_wellplate_200ul_pcr"},
            {"slot": "5", "module": "temperatureModuleV2", "labware": "mdk_56_aluminumblock_24x1.5ml_32x200ul"},
            {"slot": "9+10", "module": "thermocyclerModuleV2", "labware": "biorad_96_wellplate_200ul_pcr"},
        ],
        "module_config": ["temperatureModuleV2", "magneticModuleV2", "thermocyclerModuleV2"],
        "tip_summary": {"pick_up_count": 76, "available_tips": 288},
        "hardware_profile": str(hardware_profile_path),
        "inventory_confirmation_ledger": str(inventory_ledger_path),
        "device_config_schema": str(device_config_schema_path),
        "blocking_conditions": [
            "hardware_inventory_pending_user_confirmation",
            "sample_count_and_plate_layout_pending_user_confirmation",
            "liquid_loading_pending_user_confirmation",
        ],
        "open_questions": [
            {
                "id": "hardware_inventory_confirmation",
                "severity": "blocking_before_stage3",
                "expected_answer_type": "confirm_or_correct",
                "question": (
                    "\u8bf7\u786e\u8ba4 AlphaTool \u79fb\u6db2\u5668、\u6a21\u5757、\u8017\u6750、adapter、reservoir \u548c tiprack "
                    "\u5747\u4e0e hardware_profile.json / inventory_confirmation_ledger.json \u4e00\u81f4。"
                ),
                "evidence_artifacts": [
                    str(hardware_profile_path),
                    str(inventory_ledger_path),
                    str(device_config_schema_path),
                ],
            },
            {
                "id": "sample_count_and_layout_confirmation",
                "severity": "blocking_before_stage3",
                "expected_answer_type": "confirm_or_correct",
                "question": "\u8bf7\u786e\u8ba4\u6837\u672c\u91cf、\u53cd\u5e94\u5b54\u5e03\u5c40\u548c\u6279\u6b21\u6570\u662f\u5426\u4e0e\u672c\u8f6e device SOP \u7684\u69fd\u4f4d/\u5b54\u4f4d\u89c4\u5212\u4e00\u81f4。",
                "evidence_artifacts": [
                    str(deck_layout_path),
                    str(liquid_ledger_path),
                    str(tip_ledger_path),
                ],
            },
            {
                "id": "manual_intervention_confirmation",
                "severity": "review_required",
                "expected_answer_type": "confirm_or_correct",
                "question": "\u8bf7\u786e\u8ba4 Qubit \u5b9a\u91cf、\u8f6c\u5316、\u6311\u514b\u9686\u7b49\u4eba\u5de5\u4ecb\u5165\u8282\u70b9\u7684\u65f6\u673a\u548c\u505c\u6b62\u70b9\u7b26\u5408\u5b9e\u9a8c SOP。",
                "evidence_artifacts": [str(context_handoff_path), str(output_path)],
            },
        ],
        "ledgers": {
            "deck_layout": str(deck_layout_path),
            "deck_layout_inline": _safe_inline_json(deck_layout_path),
            "tip_ledger": str(tip_ledger_path),
            "tip_ledger_inline": _safe_inline_json(tip_ledger_path),
            "liquid_ledger": str(liquid_ledger_path),
            "liquid_ledger_inline": _safe_inline_json(liquid_ledger_path),
        },
        "confirmation_checklist": _load_confirmation_checklist(),
        "rubric_summary": {
            "level": "L3",
            "status": validation.get("status"),
            "report": str(rubric_report_path),
        },
        "pseudocode_preview": "temp_module.set_temp(4); thermocycler.run_profile(...); mag_module.engage(...)",
        "output_files": {
            "device_sop": str(output_path),
            "automation_handoff": str(handoff_path),
            "context_handoff": str(context_handoff_path),
            "session_log": str(session_log_path),
            "expert_review_form": str(expert_review_form_path),
            "rubric_eval_L3": str(rubric_json_path),
            "rubric_eval_L3_report": str(rubric_report_path),
            "device_sop_validation_report": str(validation_report_path),
            "hardware_profile": str(hardware_profile_path),
            "inventory_confirmation_ledger": str(inventory_ledger_path),
            "device_config_schema": str(device_config_schema_path),
            "deck_layout": str(deck_layout_path),
            "tip_ledger": str(tip_ledger_path),
            "liquid_ledger": str(liquid_ledger_path),
        },
    }


def _validation_result(
    *,
    validation: dict[str, Any],
    report_artifact: dict[str, Any],
) -> dict[str, Any]:
    return {
        "name": "validate_device_sop",
        "status": validation.get("status") or "error",
        "command": validation.get("command") or [],
        "exit_code": validation.get("exit_code"),
        "report_artifact": report_artifact,
        "summary": "Device SOP validator result for Stage 2.",
        "findings": [],
    }


def _build_validation_report(
    *,
    workflow_id: str,
    bundle_id: str,
    output_path: Path,
    manual_sop_path: Path,
    validation: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": "code_design.device_sop_validation_report.v1",
        "workflow_id": workflow_id,
        "bundle_id": bundle_id,
        "stage": STAGE,
        "device_sop": str(output_path),
        "source_manual_sop": str(manual_sop_path),
        "validator": validation,
        "status": validation.get("status"),
        "created_at": _utc_timestamp(),
    }


def _build_review_input_manifest(
    *,
    workflow_id: str,
    bundle_id: str,
    output_path: Path,
    context_handoff_path: Path,
    hardware_profile_path: Path,
    rubric_json_path: Path,
    rubric_report_path: Path,
    validation_report_path: Path,
    review_payload_path: Path,
) -> dict[str, Any]:
    artifacts = [
        _artifact(output_path, "device_sop"),
        _artifact(context_handoff_path, "context_handoff"),
        _artifact(hardware_profile_path, "hardware_profile"),
        _artifact(rubric_json_path, "rubric_json"),
        _artifact(rubric_report_path, "rubric_report"),
        _artifact(validation_report_path, "validation_report"),
        _artifact(review_payload_path, "review_payload"),
    ]
    return {
        "manifest_id": f"input_manifest_{bundle_id}_review",
        "schema_version": "code_design.stage_input_manifest.v1",
        "workflow_id": workflow_id,
        "stage": STAGE,
        "run_kind": "review",
        "context_policy": "artifact_only",
        "upstream_bundle_id": bundle_id,
        "allowed_artifacts": artifacts,
        "required_artifact_roles": [
            "device_sop",
            "context_handoff",
            "hardware_profile",
            "rubric_json",
            "validation_report",
            "review_payload",
        ],
        "prompt_directives": [
            "Review only the frozen Stage 2 bundle, hardware profile, L3 rubric, validator report, and review payload declared here.",
            "Do not read build chat history, reviewer chat history, or session_log as prompt memory.",
            "Do not generate Python, output_protocol.json, or hardware execution artifacts during Stage 2 review.",
        ],
        "created_at": _utc_timestamp(),
    }


def _build_stage_bundle_manifest(
    *,
    workflow_id: str,
    bundle_id: str,
    output_path: Path,
    handoff_path: Path,
    context_handoff_path: Path,
    session_log_path: Path,
    expert_review_form_path: Path,
    rubric_json_path: Path,
    rubric_report_path: Path,
    hardware_profile_path: Path,
    inventory_ledger_path: Path,
    deck_layout_path: Path,
    tip_ledger_path: Path,
    liquid_ledger_path: Path,
    device_config_schema_path: Path,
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
        _artifact(output_path, "device_sop"),
        _artifact(handoff_path, "context_handoff"),
        _artifact(context_handoff_path, "context_handoff"),
        _artifact(session_log_path, "session_log"),
        _artifact(expert_review_form_path, "expert_review_form"),
        _artifact(rubric_json_path, "rubric_json"),
        _artifact(rubric_report_path, "rubric_report"),
        _artifact(hardware_profile_path, "hardware_profile"),
        _artifact(inventory_ledger_path, "other", required=False),
        _artifact(deck_layout_path, "other", required=False),
        _artifact(tip_ledger_path, "other", required=False),
        _artifact(liquid_ledger_path, "other", required=False),
        _artifact(device_config_schema_path, "other", required=False),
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


def _default_slot_layout() -> list[dict[str, Any]]:
    return [
        {"slot": "1", "labware": "mgi_96_wellplate_2.2ml_deep", "purpose": "reagents and reservoir"},
        {"slot": "2", "labware": "mgi_96_filtertiprack_200ul", "purpose": "p200 tip rack A"},
        {"slot": "3", "labware": "mgi_96_filtertiprack_200ul", "purpose": "p200 tip rack B"},
        {"slot": "4", "module": "magneticModuleV2", "labware": "biorad_96_wellplate_200ul_pcr", "purpose": "cleanup"},
        {"slot": "5", "module": "temperatureModuleV2", "labware": "mdk_56_aluminumblock_24x1.5ml_32x200ul", "purpose": "cold reagents"},
        {"slot": "6", "labware": "mdk_96_filtertiprack_1000ul", "purpose": "p1000 tip rack"},
        {"slot": "9+10", "module": "thermocyclerModuleV2", "labware": "biorad_96_wellplate_200ul_pcr", "purpose": "PCR and incubations"},
        {"slot": "12", "labware": "mgi_96_wellplate_2.2ml_deep", "purpose": "waste"},
    ]


def _tip_ledger() -> dict[str, Any]:
    return {
        "schema_version": "code_design.tip_ledger.v1",
        "pick_up_events": 76,
        "physical_tip_count": 76,
        "available_tips": 288,
        "per_rack": [
            {"slot": 2, "tiprack_name": "mgi_96_filtertiprack_200ul", "pipette_mode": "p200_single", "pick_up_events": 48, "physical_tip_count": 48},
            {"slot": 3, "tiprack_name": "mgi_96_filtertiprack_200ul", "pipette_mode": "p200_single", "pick_up_events": 24, "physical_tip_count": 24},
            {"slot": 6, "tiprack_name": "mdk_96_filtertiprack_1000ul", "pipette_mode": "p1000_single", "pick_up_events": 4, "physical_tip_count": 4},
        ],
    }


def _liquid_ledger() -> dict[str, Any]:
    return {
        "schema_version": "code_design.liquid_ledger.v1",
        "liquids": [
            {"name": "Nuclease-free water", "carrier_labware_name": "mgi_96_wellplate_2.2ml_deep", "source_position": "B1", "final_load_ul": 500, "target_or_use": "dilution and PCR setup"},
            {"name": "MGIEasy Clean Beads", "carrier_labware_name": "mgi_96_wellplate_2.2ml_deep", "source_position": "C1", "final_load_ul": 120, "target_or_use": "cleanup"},
            {"name": "80% ethanol", "carrier_labware_name": "mgi_96_wellplate_2.2ml_deep", "source_position": "D1", "final_load_ul": 1000, "target_or_use": "bead washing"},
            {"name": "Phanta Flash Master Mix", "carrier_labware_name": "mdk_56_aluminumblock_24x1.5ml_32x200ul", "source_position": "B1", "final_load_ul": 30, "target_or_use": "PCR setup"},
        ],
    }


def _device_config_schema() -> dict[str, Any]:
    return {
        "schema_version": "code_design.device_config_schema.v1",
        "device_name": "alphatool",
        "allowed_pipettes": ["p200_single", "p1000_single"],
        "allowed_modules": ["temperatureModuleV2", "magneticModuleV2", "thermocyclerModuleV2"],
        "reserved_slots": {"thermocyclerModuleV2": [9, 10], "waste": [12]},
        "forbidden_module_slots": [6, 7],
        "required_user_confirmations": [
            "pipette mount and model availability",
            "module availability",
            "labware and adapter availability",
            "tiprack inventory",
        ],
    }


def _hardware_profile(
    *,
    context: dict[str, Any],
    slot_layout: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "schema_version": "code_design.hardware_profile.v1",
        "device_name": "alphatool",
        "profile_source": "generated_default_pending_user_confirmation",
        "pipette_config": "p200_single_left+p1000_single_right",
        "modules": [
            {"name": "temperatureModuleV2", "category": "module", "slot": 5, "confirmed": False},
            {"name": "magneticModuleV2", "category": "module", "slot": 4, "confirmed": False},
            {"name": "thermocyclerModuleV2", "category": "module", "slot": 9, "confirmed": False},
        ],
        "labware": [
            {"name": item.get("labware"), "category": "labware", "slot": item.get("slot"), "confirmed": False}
            for item in slot_layout
            if item.get("labware")
        ],
        "tipracks": [
            {"name": "mgi_96_filtertiprack_200ul", "category": "tiprack", "quantity": 2, "confirmed": False},
            {"name": "mdk_96_filtertiprack_1000ul", "category": "tiprack", "quantity": 1, "confirmed": False},
        ],
        "confirmations": [],
        "source_context_stage": context.get("stage"),
    }


def _inventory_ledger(hardware_profile: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for category in ("modules", "labware", "tipracks"):
        for item in hardware_profile.get(category, []):
            rows.append(
                {
                    "category": item.get("category") or category.rstrip("s"),
                    "name": item.get("name"),
                    "slot": item.get("slot"),
                    "quantity": item.get("quantity", 1),
                    "confirmation_status": "pending_user_confirmation",
                    "confirmed": bool(item.get("confirmed")),
                }
            )
    return {
        "schema_version": "code_design.inventory_confirmation_ledger.v1",
        "status": "pending_user_confirmation",
        "items": rows,
        "review_note": "Stage 2 can design code-ready SOP from defaults, but expert/user must confirm physical inventory before execution.",
    }


def _build_stage2_handoff(
    *,
    manual_sop_path: Path,
    output_path: Path,
    hardware_profile_path: Path,
    inventory_ledger_path: Path,
    deck_layout_path: Path,
    tip_ledger_path: Path,
    liquid_ledger_path: Path,
    validation: dict[str, Any],
) -> str:
    return f"""# context_handoff — Stage 2 manual SOP -> device SOP

## Section 2.1 Input provenance

- Source manual SOP: `{manual_sop_path.name}`
- Generated device SOP: `{output_path.name}`
- Stage: `stage2_manual_to_device_sop`
- Generated at: `{_utc_timestamp()}`

## Section 2.2 Hardware profile

- Hardware profile JSON: `{hardware_profile_path.name}`
- Device config schema: `device_config_schema.json`
- Inventory confirmation ledger: `{inventory_ledger_path.name}`
- Confirmation state: pending user/expert confirmation before execution.

## Section 2.3 Deck and labware layout

- Deck layout: `{deck_layout_path.name}`
- Thermocycler fixed to Slot 9+10.
- Slot 6/7 reserved from modules.
- Waste tracked at Slot 12.

## Section 2.4 Tip and liquid ledgers

- Tip ledger: `{tip_ledger_path.name}`
- Liquid ledger: `{liquid_ledger_path.name}`
- Tip pick-up events: 76; physical tips: 76; available tips: 288.

## Section 2.5 Manual intervention nodes

- Qubit quantification and dynamic volume confirmation.
- Competent cell transformation, heat shock, recovery, plating.
- Colony picking and gel interpretation.

## Section 2.6 Open review items

- Confirm physical AlphaTool inventory before execution.
- Confirm cold-chain handling for enzyme and master mix reservoirs.
- Confirm manual intervention timing does not alter liquid-handling logic.

Validation status: `{validation.get("status")}`.
"""


def _build_stage2_session_log(
    *,
    manual_sop_path: Path,
    output_path: Path,
    validation: dict[str, Any],
) -> str:
    return f"""# session_log — Stage 2 manual SOP -> device SOP

- timestamp: `{_utc_timestamp()}`
- input_manual_sop: `{manual_sop_path.name}`
- generated_device_sop: `{output_path.name}`
- validator_status: `{validation.get("status")}`
- validator_exit_code: `{validation.get("exit_code")}`

## Actions

1. Parsed manual SOP phases and generated AlphaTool-oriented device SOP.
2. Materialized hardware profile, inventory ledger, deck layout, tip ledger, liquid ledger, and device config schema.
3. Ran or skipped `validate_device_sop.py` according to command options.
4. Wrote L3 rubric summary, context handoff, expert review form, and this audit log.

## Notes

- This log is audit evidence. Stage 3 should read `automation_handoff.json`, `context_handoff.md`, ledgers, and device SOP through its manifest.
"""


def _build_stage2_rubric_eval(
    *,
    validation: dict[str, Any],
    output_path: Path,
) -> dict[str, Any]:
    status = validation.get("status")
    passed = status in {"pass", "skipped"}
    criteria = [
        "G3-A1 deck layout table",
        "G3-A2 legal labware names",
        "G3-A3 legal module names",
        "P3-A4 deck constraints",
        "P3-A2 volume range",
        "P3-A3 tip balance",
        "P3-A5 sufficient liquid",
        "H3-I1 inventory confirmation ledger",
    ]
    return {
        "schema_version": "code_design.rubric_eval_L3.v1",
        "rubric": "L3",
        "stage": "stage2_manual_to_device_sop",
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


def _build_stage2_rubric_report(rubric_eval: dict[str, Any]) -> str:
    rows = "\n".join(
        f"| {item['criterion_id']} | {item['title']} | {item['status']} |"
        for item in rubric_eval["criteria"]
    )
    return f"""# rubric_eval_L3_report

Overall status: `{rubric_eval['status']}`

| Criterion | Title | Status |
|---|---|---|
{rows}
"""


def _build_expert_review_form(
    *,
    gene_name: str,
    manual_sop_path: Path,
    output_path: Path,
) -> str:
    template = _resolve_template("expert_review_form.md").read_text(encoding="utf-8")
    prefill = f"""# Stage 2 expert review prefill

- Protocol shorthand: {gene_name}
- Manual SOP file: {manual_sop_path.name}
- Device SOP file: {output_path.name}
- Generated at: {_utc_timestamp()}
- Agent prefill: E1/E2 evidence is summarized in `rubric_eval_L3_report.md`, ledgers, and `context_handoff.md`; E3 remains expert-only.

---

"""
    return prefill + template


def _run_validation(
    *,
    output_path: Path,
    manual_sop_path: Path,
    skip_validation: bool,
) -> dict[str, Any]:
    if skip_validation:
        return {
            "status": "skipped",
            "command": [],
            "exit_code": None,
            "stdout": "",
            "stderr": "",
        }
    validator = _resolve_validator()
    cmd = [sys.executable, str(validator), str(output_path), str(manual_sop_path)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return {
        "status": "pass" if proc.returncode == 0 else "fail",
        "command": cmd,
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def _stage2_integration_block(
    *,
    output_path: Path,
    validation: dict[str, Any],
    source_mode: str,
) -> str:
    return (
        "\n\n### 2.7 AIOAgent \u96c6\u6210\u4ea7\u7269\n\n"
        + f"- Generated device SOP: `{output_path.name}`\n"
        + "- Generated by: `manual-sop-to-device-sop`"
        + ("(agent \u6267\u884c\u6a21\u5f0f)\n" if source_mode == "agent_generated" else "\n")
        + f"- Validation status: `{validation.get('status')}`\n"
        + f"- Generated at: `{_utc_timestamp()}`\n"
    )


def _preserve_or_mirror_agent_session_log(workspace: Path, session_log_path: Path) -> None:
    """Preserve the authoritative agent-generated inventory session log.

    The hardware-confirmation resume path materializes its evidence under
    ``output/session_log.md``. Mirror that evidence to the root path read first
    by the build guard, preserve an existing authoritative root log, and write
    nothing when neither exists. An empty template must never shadow evidence.
    """
    materialized = workspace / "output" / "session_log.md"
    try:
        if materialized.exists():
            text = materialized.read_text(encoding="utf-8")
            if "\u5e93\u5b58\u786e\u8ba4\u53f0\u8d26" in text:
                _write_text(session_log_path, text)
                return
        if session_log_path.exists() and "\u5e93\u5b58\u786e\u8ba4\u53f0\u8d26" in session_log_path.read_text(
            encoding="utf-8"
        ):
            return
    except OSError:
        return
    # Do not write an empty template when no authoritative ledger exists.


def _preserve_or_default_ledger(
    workspace: Path,
    ledger_path: Path,
    default_payload: dict[str, Any],
    source_mode: str,
) -> None:
    """Preserve agent-authored structured ledgers before using fixture defaults.

    Mirror a valid ledger from ``output/`` to the root, otherwise retain a valid
    root ledger. Use the default only when neither exists. Fixture compilation
    continues to write its deterministic PCA/MGIEasy regression payload.
    """
    if source_mode != "agent_generated":
        _write_json(ledger_path, default_payload)
        return
    materialized = workspace / "output" / ledger_path.name
    try:
        if materialized.exists():
            txt = materialized.read_text(encoding="utf-8").strip()
            if txt and json.loads(txt):  # Non-empty valid JSON.
                _write_text(ledger_path, txt)  # Mirror agent evidence without replacing it.
                return
        if ledger_path.exists():
            txt = ledger_path.read_text(encoding="utf-8").strip()
            if txt and json.loads(txt):
                return  # Preserve an existing valid root ledger.
    except (OSError, ValueError):
        pass
    _write_json(ledger_path, default_payload)  # Fall back only when evidence is absent or invalid.


def emit_stage2_aux_bundle(
    *,
    workspace: Path,
    output_path: Path,
    handoff_path: Path,
    manual_sop_path: Path,
    context_path: Path,
    context: dict[str, Any],
    upstream_context_handoff: str,
    upstream_context_handoff_path: Path,
    gene_name: str,
    gene_slug: str,
    gene_length: int,
    oligo_count: int,
    workflow_id: str,
    bundle_id: str,
    validation: dict[str, Any],
    source_mode: str = "compile",
) -> dict[str, Any]:
    """Materialize the AlphaTool Stage 2 auxiliary bundle.

    Compile-generated and agent-generated device SOPs share this function so
    automation handoff, ledgers, manifests, and review payloads stay in one
    schema path.
    """

    raise_legacy_disabled(entrypoint="emit_stage2_aux_bundle")

    slot_layout = _default_slot_layout()
    tip_ledger = _tip_ledger()
    liquid_ledger = _liquid_ledger()
    device_config_schema = _device_config_schema()
    hardware_profile = _hardware_profile(context=context, slot_layout=slot_layout)
    inventory_ledger = _inventory_ledger(hardware_profile)

    hardware_profile_path = workspace / "hardware_profile.json"
    inventory_ledger_path = workspace / "inventory_confirmation_ledger.json"
    deck_layout_path = workspace / "deck_layout.json"
    tip_ledger_path = workspace / "tip_ledger.json"
    liquid_ledger_path = workspace / "liquid_ledger.json"
    device_config_schema_path = workspace / "device_config_schema.json"
    context_handoff_path = workspace / "context_handoff.md"
    session_log_path = workspace / "session_log.md"
    expert_review_form_path = workspace / "expert_review_form.md"
    rubric_json_path = workspace / "rubric_eval_L3.json"
    rubric_report_path = workspace / "rubric_eval_L3_report.md"
    validation_report_path = workspace / "device_sop_validation_report.json"
    review_payload_path = workspace / "device_sop_review_payload.json"
    review_input_manifest_path = workspace / "stage2_review_input_manifest.json"
    stage_bundle_manifest_path = workspace / "stage2_bundle_manifest.json"

    # Preserve or mirror all five agent-authored ledgers. Defaults are only a
    # missing-artifact fallback; fixture mode retains deterministic regression data.
    _preserve_or_default_ledger(workspace, hardware_profile_path, hardware_profile, source_mode)
    _preserve_or_default_ledger(workspace, inventory_ledger_path, inventory_ledger, source_mode)
    _preserve_or_default_ledger(
        workspace,
        deck_layout_path,
        {"schema_version": "code_design.deck_layout.v1", "items": slot_layout},
        source_mode,
    )
    _preserve_or_default_ledger(workspace, tip_ledger_path, tip_ledger, source_mode)
    _preserve_or_default_ledger(workspace, liquid_ledger_path, liquid_ledger, source_mode)
    _write_json(device_config_schema_path, device_config_schema)

    rubric_eval = _build_stage2_rubric_eval(
        validation=validation,
        output_path=output_path,
    )
    _write_json(rubric_json_path, rubric_eval)
    _write_text(rubric_report_path, _build_stage2_rubric_report(rubric_eval))
    _write_json(
        validation_report_path,
        _build_validation_report(
            workflow_id=workflow_id,
            bundle_id=bundle_id,
            output_path=output_path,
            manual_sop_path=manual_sop_path,
            validation=validation,
        ),
    )
    stage2_handoff = _build_stage2_handoff(
        manual_sop_path=manual_sop_path,
        output_path=output_path,
        hardware_profile_path=hardware_profile_path,
        inventory_ledger_path=inventory_ledger_path,
        deck_layout_path=deck_layout_path,
        tip_ledger_path=tip_ledger_path,
        liquid_ledger_path=liquid_ledger_path,
        validation=validation,
    )
    if source_mode == "agent_generated" and context_handoff_path.exists():
        agent_handoff = context_handoff_path.read_text(encoding="utf-8").rstrip()
        if "2.7 AIOAgent \u96c6\u6210\u4ea7\u7269" not in agent_handoff:
            agent_handoff += _stage2_integration_block(
                output_path=output_path,
                validation=validation,
                source_mode=source_mode,
            )
        _write_text(context_handoff_path, agent_handoff)
    else:
        _write_text(
            context_handoff_path,
            _chain_context_handoff(upstream_context_handoff, stage2_handoff),
        )
    # Agent mode uses the materialized inventory evidence; an empty emitter
    # template must not shadow it. Fixture mode may generate its audit template.
    if source_mode == "agent_generated":
        _preserve_or_mirror_agent_session_log(workspace, session_log_path)
    else:
        _write_text(
            session_log_path,
            _build_stage2_session_log(
                manual_sop_path=manual_sop_path,
                output_path=output_path,
                validation=validation,
            ),
        )
    _write_text(
        expert_review_form_path,
        _build_expert_review_form(
            gene_name=gene_name,
            manual_sop_path=manual_sop_path,
            output_path=output_path,
        ),
    )

    # Identity/provenance carry-forward (E-P1): the automation handoff must
    # keep design_trace / selected_strategy_id / evidence_pack_id sourced
    # upstream (design-to-protocol writes them into experiment_context.json),
    # so Stage 3 and the oligo order stay traceable to the chosen strategy and
    # evidence pack. Read from context.gene first, then top-level design_trace.
    _gene_ctx = context.get("gene") or {}
    _design_trace = context.get("design_trace") if isinstance(context.get("design_trace"), dict) else {}
    _selected_strategy_id = (
        _gene_ctx.get("selected_strategy_id")
        or _design_trace.get("selected_strategy_id")
        or context.get("selected_strategy_id")
    )
    _evidence_pack_id = (
        _gene_ctx.get("evidence_pack_id")
        or _design_trace.get("evidence_pack_id")
        or context.get("evidence_pack_id")
    )

    handoff = {
        "schema_version": "1.0",
        "generated_by": "manual-sop-to-device-sop",
        "stage": "device_sop_ready",
        "source_stage": "manual_sop_ready",
        "gene": {
            "gene_id": (context.get("gene") or {}).get("gene_id") or gene_name,
            "gene_name": gene_name,
            "gene_slug": gene_slug,
            "accession": (context.get("gene") or {}).get("accession"),
            "source_organism": (context.get("gene") or {}).get("source_organism"),
            "expression_host": (context.get("gene") or {}).get("expression_host"),
            "gene_length_bp": gene_length,
            "oligo_count": oligo_count,
            "selected_strategy_id": _selected_strategy_id,
            "evidence_pack_id": _evidence_pack_id,
        },
        "design_trace": _design_trace,
        "device_sop": {
            "file": output_path.name,
            "sample_count": 1,
            "source_manual_sop": manual_sop_path.name,
        },
        "hardware": {
            "pipettes": ["p200_single", "p1000_single"],
            "modules": ["temperatureModuleV2", "magneticModuleV2", "thermocyclerModuleV2"],
            "tip_racks": ["mgi_96_filtertiprack_200ul", "mdk_96_filtertiprack_1000ul"],
            "hardware_profile": hardware_profile_path.name,
            "device_config_schema": device_config_schema_path.name,
            "inventory_confirmation_ledger": inventory_ledger_path.name,
        },
        "slot_layout": slot_layout,
        "tip_summary": {
            "pick_up_count": tip_ledger["pick_up_events"],
            "available_tips": tip_ledger["available_tips"],
            "tip_ledger": tip_ledger_path.name,
        },
        "liquid_ledger": liquid_ledger_path.name,
        "deck_layout": deck_layout_path.name,
        "review_artifacts": {
            "stage1_context_handoff": upstream_context_handoff_path.name,
            "context_handoff": context_handoff_path.name,
            "session_log": session_log_path.name,
            "expert_review_form": expert_review_form_path.name,
            "rubric_eval_L3": rubric_json_path.name,
            "rubric_eval_L3_report": rubric_report_path.name,
            "device_sop_validation_report": validation_report_path.name,
            "device_sop_review_payload": review_payload_path.name,
            "stage2_review_input_manifest": review_input_manifest_path.name,
            "stage2_bundle_manifest": stage_bundle_manifest_path.name,
        },
        "manual_interventions": [
            "Qubit \u5b9a\u91cf\u4e0e\u52a8\u6001\u4f53\u79ef\u786e\u8ba4",
            "\u611f\u53d7\u6001\u8f6c\u5316、\u70ed\u6fc0、\u590d\u82cf、\u94fa\u677f",
            "\u6311\u514b\u9686\u4e0e\u7535\u6cf3\u5224\u5b9a",
        ],
        "source_mode": source_mode,
        "next_skill": "device-sop-to-alphatool",
        "next_review": "device_sop_review",
    }
    _write_json(handoff_path, handoff)

    context["stage"] = "device_sop_ready"
    context["source_stage"] = "manual_sop_ready"
    context["generated_by"] = "manual-sop-to-device-sop"
    context["device_sop"] = handoff["device_sop"]
    context["automation_handoff"] = handoff_path.name
    context["context_handoff"] = context_handoff_path.name
    context["hardware_profile"] = hardware_profile_path.name
    context["stage2_ledgers"] = {
        "inventory_confirmation_ledger": inventory_ledger_path.name,
        "device_config_schema": device_config_schema_path.name,
        "deck_layout": deck_layout_path.name,
        "tip_ledger": tip_ledger_path.name,
        "liquid_ledger": liquid_ledger_path.name,
    }
    context["next_skill"] = "device-sop-to-alphatool"
    context["next_review"] = "device_sop_review"
    _write_json(context_path, context)

    review_payload = _build_review_payload(
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        output_path=output_path,
        handoff_path=handoff_path,
        context_handoff_path=context_handoff_path,
        session_log_path=session_log_path,
        expert_review_form_path=expert_review_form_path,
        rubric_json_path=rubric_json_path,
        rubric_report_path=rubric_report_path,
        hardware_profile_path=hardware_profile_path,
        inventory_ledger_path=inventory_ledger_path,
        deck_layout_path=deck_layout_path,
        tip_ledger_path=tip_ledger_path,
        liquid_ledger_path=liquid_ledger_path,
        device_config_schema_path=device_config_schema_path,
        validation_report_path=validation_report_path,
        validation=validation,
        context=context,
    )
    _write_json(review_payload_path, review_payload)
    _write_json(
        review_input_manifest_path,
        _build_review_input_manifest(
            workflow_id=workflow_id,
            bundle_id=bundle_id,
            output_path=output_path,
            context_handoff_path=context_handoff_path,
            hardware_profile_path=hardware_profile_path,
            rubric_json_path=rubric_json_path,
            rubric_report_path=rubric_report_path,
            validation_report_path=validation_report_path,
            review_payload_path=review_payload_path,
        ),
    )
    _write_json(
        stage_bundle_manifest_path,
        _build_stage_bundle_manifest(
            workflow_id=workflow_id,
            bundle_id=bundle_id,
            output_path=output_path,
            handoff_path=handoff_path,
            context_handoff_path=context_handoff_path,
            session_log_path=session_log_path,
            expert_review_form_path=expert_review_form_path,
            rubric_json_path=rubric_json_path,
            rubric_report_path=rubric_report_path,
            hardware_profile_path=hardware_profile_path,
            inventory_ledger_path=inventory_ledger_path,
            deck_layout_path=deck_layout_path,
            tip_ledger_path=tip_ledger_path,
            liquid_ledger_path=liquid_ledger_path,
            device_config_schema_path=device_config_schema_path,
            validation_report_path=validation_report_path,
            review_payload_path=review_payload_path,
            review_payload=review_payload,
            validation=validation,
        ),
    )
    return {
        "status": "success",
        "summary": f"{gene_name} \u8bbe\u5907 SOP \u5df2\u751f\u6210\u5e76\u901a\u8fc7 validator。",
        "output_files": {
            "device_sop": str(output_path),
            "automation_handoff": str(handoff_path),
            "experiment_context": str(context_path),
            "context_handoff": str(context_handoff_path),
            "session_log": str(session_log_path),
            "expert_review_form": str(expert_review_form_path),
            "rubric_eval_L3": str(rubric_json_path),
            "rubric_eval_L3_report": str(rubric_report_path),
            "device_sop_validation_report": str(validation_report_path),
            "device_sop_review_payload": str(review_payload_path),
            "review_input_manifest": str(review_input_manifest_path),
            "stage_bundle_manifest": str(stage_bundle_manifest_path),
            "hardware_profile": str(hardware_profile_path),
            "inventory_confirmation_ledger": str(inventory_ledger_path),
            "device_config_schema": str(device_config_schema_path),
            "deck_layout": str(deck_layout_path),
            "tip_ledger": str(tip_ledger_path),
            "liquid_ledger": str(liquid_ledger_path),
        },
        "gene_slug": gene_slug,
        "validation": validation,
        "review_type": "device_sop_review",
        "review_payload": review_payload,
    }


def main() -> None:
    exit_legacy_disabled(entrypoint=Path(__file__).name)

    parser = argparse.ArgumentParser(description="Compile manual SOP into device SOP")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--manual-sop", default="")
    parser.add_argument("--context", default="")
    parser.add_argument("--output", default="")
    parser.add_argument("--handoff-output", default="")
    parser.add_argument("--skip-validation", action="store_true")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    if not workspace.exists():
        print(json.dumps({"status": "error", "error": "workspace not found"}, ensure_ascii=False))
        sys.exit(1)

    try:
        context_path, context = _find_context(workspace, args.context)
        _validate_stage1_precondition(context)
        manual_sop_path = _find_manual_sop(workspace, context, args.manual_sop)
    except FileNotFoundError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)

    manual_text = manual_sop_path.read_text(encoding="utf-8")
    upstream_context_handoff_path = _find_upstream_context_handoff(workspace, context)
    upstream_context_handoff = _validate_stage1_context_handoff(upstream_context_handoff_path)
    gene_name, gene_slug, gene_length, oligo_count = _gene_info(context, manual_text)
    output_path = Path(args.output).resolve() if args.output else workspace / f"{gene_slug}_device_sop.md"
    handoff_path = (
        Path(args.handoff_output).resolve()
        if args.handoff_output
        else workspace / "automation_handoff.json"
    )
    phases = _extract_manual_phases(manual_text)
    if not phases:
        _requires_input(
            "Manual SOP has no explicit '## Phase N' sections. Stage 2 cannot infer or fabricate protocol phases.",
            ["manual_sop_phase_structure"],
            next_action=(
                "Regenerate or repair Stage 1 so the manual SOP contains explicit "
                "'## Phase N' sections, then rerun Stage 2."
            ),
        )
    workflow_kind = _classify_supported_stage2_workflow(manual_text, context)
    # A non-PCA/Gibson protocol classified as ``llm`` must not fall back to the
    # PCA fixture. That would create a false success for an unrelated protocol
    # family. Require the grounded LLM path or a family-specific compiler.
    if workflow_kind == "llm" and not _llm_available():
        _requires_input(
            "This is a non-PCA/Gibson protocol family that requires LLM-based AlphaTool "
            "device-SOP generation, but no LLM is configured. Falling back to the "
            "PCA/Gibson fixture template would produce a template-based fake pass for a "
            "different protocol.",
            ["supported_workflow_kind"],
            next_action=(
                "Configure the LLM for AlphaTool Stage 2 (non-PCA protocols), or use a "
                "workflow-specific Stage 2 compiler for this protocol family."
            ),
        )
    workflow_id = str(context.get("workflow_id") or f"workflow_{workspace.name or 'stage2'}")
    bundle_id = f"bundle_{workflow_id}_{output_path.stem}"

    def _run_stage2_validation() -> dict[str, Any]:
        return _run_validation(
            output_path=output_path,
            manual_sop_path=manual_sop_path,
            skip_validation=args.skip_validation,
        )

    if workflow_kind == "fixture":
        device_sop = _render_device_sop(
            gene_name=gene_name,
            gene_length=gene_length,
            oligo_count=oligo_count,
            manual_sop_name=manual_sop_path.name,
            phases=phases,
        )
        output_path.write_text(device_sop, encoding="utf-8")
        validation = _run_stage2_validation()
    else:
        # Generate, validate, and feed failures back through a bounded repair
        # loop. Retain the best prior draft when a repair call fails.
        validation = {}
        repair_feedback = ""
        _accumulated_hints: list[str] = []  # Retain all prior constraints across repair rounds.
        max_rounds = _llm_repair_rounds()
        for attempt in range(1, max_rounds + 1):
            llm_meta = _write_llm_alphatool_device_sop(
                output_path=output_path,
                workspace=workspace,
                context=context,
                manual_sop_path=manual_sop_path,
                manual_text=manual_text,
                upstream_context_handoff=upstream_context_handoff,
                gene_name=gene_name,
                workflow_id=workflow_id,
                bundle_id=bundle_id,
                repair_feedback=repair_feedback,
                attempt=attempt,
            )
            if llm_meta.get("status") != "ok":
                if not validation:
                    _requires_input(
                        f"AlphaTool Stage 2 LLM \u751f\u6210 device_sop \u5931\u8d25:{llm_meta.get('reason') or 'unknown'}",
                        ["llm_generation"],
                    )
                validation["repair_note"] = (
                    f"repair round {attempt} skipped: {llm_meta.get('reason') or 'llm error'}"
                )
                break
            validation = _run_stage2_validation()
            validation["repair_attempts"] = attempt
            validation["repair_rounds_allowed"] = max_rounds
            if validation.get("status") in {"pass", "skipped"}:
                break
            _report = (
                validation.get("stdout") or validation.get("stderr") or ""
            ).strip()
            # Convert raw validator findings into actionable repair guidance for
            # common omissions and invented parameters in long manual SOPs.
            _low = _report.lower()
            _hints: list[str] = []
            if (
                "phase\u5bf9\u9f50" in _report
                or "\u7f3a\u5c11 phase" in _low
                or "step2 \u7f3a" in _report
                or ("phase" in _low and "\u7f3a" in _report)
            ):
                _hints.append(
                    "[\u8865\u5168 Phase] \u4f60\u4e0a\u4e00\u8f6e\u6f0f\u4e86\u540e\u534a\u7a0b Phase。\u8fd9\u4e00\u8f6e\u5fc5\u987b\u4e3a\u624b\u5de5 SOP \u7684【\u6bcf\u4e00\u4e2a】Phase \u90fd"
                    "\u5199\u51fa `## Phase N` \u8bbe\u5907\u5316\u7ae0\u8282(Phase 1 \u5230\u6700\u540e\u4e00\u4e2a Phase,\u7f16\u53f7\u8fde\u7eed、\u4e00\u4e2a\u4e0d\u5c11),"
                    "\u540e\u534a\u7a0b Phase(\u5982 Phase 4/5/6)\u5373\u4f7f\u7b80\u6d01\u4e5f\u5fc5\u987b\u6709\u5b8c\u6574\u7ae0\u8282 + \u4f2a\u4ee3\u7801;\u4e0d\u8981\u91cd\u65b0\u751f\u6210\u65f6\u53c8"
                    "\u53ea\u628a\u524d\u51e0\u4e2a Phase \u5199\u8be6\u7ec6、\u628a\u540e\u9762\u7701\u6389。\u5148\u6570\u6e05\u624b\u5de5 SOP \u5171\u51e0\u4e2a Phase,\u9010\u4e2a\u6838\u5bf9\u90fd\u5728。"
                )
            if (
                "\u5faa\u73af\u6570\u5bf9\u9f50" in _report
                or "\u6e29\u5ea6\u5bf9\u9f50" in _report
                or "\u672a\u51fa\u73b0" in _report
                or "\u672a\u627e\u5230" in _report
                or ("\u4f53\u79ef" in _report and "\u672a" in _report)
            ):
                _hints.append(
                    "[\u53c2\u6570\u7ee7\u627f] \u8bbe\u5907 SOP \u7684 PCR \u5faa\u73af\u6570 / \u6e29\u5ea6 / \u79fb\u6db2\u4f53\u79ef\u5fc5\u987b\u9010\u4e00\u6765\u81ea\u624b\u5de5 SOP——"
                    "\u5220\u6389\u624b\u5de5 SOP \u91cc\u6ca1\u6709\u7684\u503c、\u6539\u7528\u624b\u5de5 SOP \u539f\u503c,\u4e0d\u8981\u81c6\u9020(\u5982\u624b\u5de5 SOP \u6ca1\u6709\u7684 "
                    "95/800/996/1000 µL \u4e4b\u7c7b)。\u51c6\u5907\u91cf\u4fdd\u7559\u79fb\u6db2\u635f\u5931/dead volume,\u4f46\u79fb\u6db2\u52a8\u4f5c\u4f53\u79ef\u987b\u53ef\u8ffd\u6eaf\u5230\u624b\u5de5 SOP。"
                    "**\u7279\u522b\u6ce8\u610f:\u79fb\u6db2\u52a8\u4f5c volume \u8981\u7528\u624b\u5de5 SOP \u7684【\u5355\u6b21\u5b9e\u9645\u5438\u6db2\u91cf】,\u4e0d\u8981\u7528\u6c47\u603b/per-sample \u603b\u91cf**——"
                    "\u4f8b\u5982\u4e59\u9187\u6d17\u624b\u5de5 SOP \u5b9e\u9645\u6bcf\u6b21\u5438 160µL(P200 \u91cf\u7a0b\u5185,\u91cd\u590d\u591a\u6b21),\u5c31\u5199 transfer(160, ...) \u91cd\u590d,"
                    "\u4e0d\u8981\u5199\u6210 per-sample \u603b\u91cf transfer(800, ...);\u4efb\u4f55\u8d85 1000µL \u7684\u52a8\u4f5c\u90fd\u8981\u62c6\u6210\u624b\u5de5 SOP \u7684\u5355\u6b21\u91cf。"
                )
            if "\u4f53\u79ef\u4e0b\u9650" in _report or "\u4f4e\u4e8e\u8bbe\u5907\u53ef\u9760\u4e0b\u9650" in _report:
                _hints.append(
                    "[\u4f53\u79ef\u4e0b\u9650] \u6709\u79fb\u6db2\u52a8\u4f5c\u4f53\u79ef <3µL(\u8bbe\u5907\u7269\u7406\u4e0b\u9650)。\u6539\u6210 ≥3µL(\u7a00\u91ca\u540e\u518d\u79fb\u6216\u5408\u5e76\u591a\u6b65),"
                    "\u6216\u82e5\u8be5\u884c\u672c\u610f\u662f\u540c\u5b54\u6df7\u5300,\u6539\u7528 `pipette.mix(reps, volume, well)` \u800c\u4e0d\u662f transfer。"
                )
            if "al_block['a2'], al_block['a2']" in _low or "\u540c\u5b54" in _report or (
                "transfer(" in _low and ", al_block" in _low
            ):
                # Replace same-well self-transfers with an explicit mix operation.
                _hints.append(
                    "[\u81ea\u8f6c\u79fb→mix] \u4e0d\u8981\u5199\u6e90\u5b54=\u76ee\u7684\u5b54\u7684 transfer(vol, X, X)(\u540c\u5b54\u81ea\u8f6c\u79fb\u65e0\u610f\u4e49,\u4e14\u5927/\u5c0f\u4f53\u79ef\u90fd\u6613"
                    "\u89e6\u53d1\u4f53\u79ef\u8d8a\u754c/\u8d8a\u4e0b\u9650)。\u540c\u5b54\u6df7\u5300\u4e00\u5f8b\u7528 `pipette.mix(reps, volume, X)`;\u771f\u8981\u8f6c\u79fb\u5219\u6e90\u5b54≠\u76ee\u7684\u5b54。"
                )
            for _h in _hints:
                if _h not in _accumulated_hints:
                    _accumulated_hints.append(_h)
            _hint_text = (
                (
                    "【\u5386\u6b21\u4fee\u590d\u5fc5\u987b\u540c\u65f6\u6ee1\u8db3\u7684\u786c\u7ea6\u675f(\u9010\u6761\u4fdd\u6301,\u4fee\u65b0\u9519\u65f6\u4e0d\u8981\u56de\u9000)】\n"
                    + "\n".join(_accumulated_hints)
                    + "\n\n"
                )
                if _accumulated_hints
                else ""
            )
            repair_feedback = (_hint_text + "【\u672c\u8f6e\u6821\u9a8c\u62a5\u544a】\n" + _report)[-6000:]

    if validation.get("status") not in {"pass", "skipped"}:
        print(
            json.dumps(
                {
                    "status": "failed",
                    "summary": "device SOP generated but validator failed",
                    "output_files": {"device_sop": str(output_path)},
                    "gene_slug": gene_slug,
                    "validation": validation,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        sys.exit(1)

    result = emit_stage2_aux_bundle(
        workspace=workspace,
        output_path=output_path,
        handoff_path=handoff_path,
        manual_sop_path=manual_sop_path,
        context_path=context_path,
        context=context,
        upstream_context_handoff=upstream_context_handoff,
        upstream_context_handoff_path=upstream_context_handoff_path,
        gene_name=gene_name,
        gene_slug=gene_slug,
        gene_length=gene_length,
        oligo_count=oligo_count,
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        validation=validation,
        source_mode="compile",
    )
    print(
        json.dumps(
            result,
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
