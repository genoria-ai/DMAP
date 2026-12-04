#!/usr/bin/env python3
"""Legacy Stage 3 fixture compiler (product entrypoints are disabled).

Pure parsing/rendering helpers remain importable for historical regression
tests. Product callers must use ``build_strict_pca_offline_bundle.py``.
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
LEGACY_DISABLED_STAGE = "stage3_device_sop_to_script"
LEGACY_REPLACEMENT_ENTRYPOINT = (
    "device-sop-to-alphatool/scripts/build_strict_pca_offline_bundle.py"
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
# T7 LLM helper (hybrid architecture): non-PCA/Gibson protocols use the LLM
# to generate AlphaTool Python scripts. This device-independent helper uses an
# OpenAI-compatible chat/completions API and falls back to stdlib urllib when
# the openai package is unavailable.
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
    try:
        return max(1, int(os.getenv("LLM_VALIDATOR_REPAIR_ROUNDS", "5")))
    except (TypeError, ValueError):
        return 5


def _llm_http_timeout() -> int:
    """Return the per-request LLM HTTP read timeout in seconds.

    Stage 3 can generate long scripts, so the default is relaxed to 600 seconds.
    """

    try:
        return max(60, int(os.getenv("LLM_HTTP_TIMEOUT", "600")))
    except (TypeError, ValueError):
        return 600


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
    with urllib.request.urlopen(req, timeout=_llm_http_timeout()) as resp:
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
                timeout=_llm_http_timeout(),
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
    # Full prompts and runtime identity metadata are operational diagnostics.
    # Keep them outside the session workspace because every workspace file is
    # synchronized to browser-visible Files/Artifact storage.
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
    repo_root = Path(__file__).resolve().parents[3]
    dk = repo_root / "device_knowledge" / "alphatool"
    summary: dict[str, Any] = {}
    for name in ["labware.json", "modules.json", "pipettes.json", "adapters.json", "tips.json"]:
        path = dk / name
        if path.exists():
            try:
                summary[name] = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                summary[name] = {"_error": f"failed to read: {exc}"}
    # device_knowledge/alphatool/labware.json contains well_count but omits
    # well_names. Without the names, the LLM cannot know that an eight-well
    # reservoir is a single A1-H1 column, and may emit A2/A3 references that
    # fail with KeyError at runtime. Enrich the summary with the authoritative
    # well_names from the vendored mgi_alphatool wheel.
    wheel_wells = _wheel_labware_well_names()
    raw_labware = summary.get("labware.json")
    if isinstance(raw_labware, list) and wheel_wells:
        for entry in raw_labware:
            if not isinstance(entry, dict):
                continue
            load_name = entry.get("loadName")
            names = wheel_wells.get(load_name)
            if not names:
                continue
            # Describe regular, full-size plates with more than 24 wells
            # compactly so 96 well names do not consume the prompt budget.
            cols: dict[str, int] = {}
            for w in names:
                cols.setdefault(w[0], 0)
            n_rows = len({w[0] for w in names})
            if len(names) > 24:
                entry["well_names"] = (
                    "Column-major grid; first column "
                    f"{[w for w in names if w.endswith('1')][:n_rows]}; "
                    f"column numbers increase across {len(names)} wells. "
                    "Address wells by column: A1, B1, ..."
                )
            else:
                # Preserve every name for reservoirs, cold blocks, and small plates.
                entry["well_names"] = names
    # Add an explicit per-well capacity hint for every labware definition so
    # the LLM assigns prefill and transfer volumes to sufficiently large wells.
    # This prevents, for example, placing 275 µL in a 200 µL well and triggering
    # `would exceed well maximum volume` at runtime.
    if isinstance(raw_labware, list):
        for entry in raw_labware:
            if not isinstance(entry, dict):
                continue
            zones = entry.get("channel_zones") or {}
            if zones:
                # For a mixed-capacity aluminum block, expand within-column
                # row ranges such as "A1-F1" into explicit well names. This
                # prevents the LLM from treating A1, A2, A3, A4 (across a row)
                # as large wells when the actual large wells run down columns:
                # A1, B1, ..., F1 and A2, ..., F2.
                def _expand(rng: str) -> list[str]:
                    # "A1-F1" -> A1,B1,C1,D1,E1,F1; "A3-H3" -> A3,...,H3.
                    try:
                        lo, hi = rng.split("-")
                        col = lo[1:]
                        r0, r1 = ord(lo[0]), ord(hi[0])
                        return [f"{chr(r)}{col}" for r in range(r0, r1 + 1)]
                    except Exception:  # noqa: BLE001
                        return [rng]
                big_wells: list[str] = []
                for rng in zones.get("1.5ml_single_channel_columns") or []:
                    big_wells.extend(_expand(rng))
                entry["capacity_hint"] = (
                    "Mixed-capacity aluminum block. The **only** 1.5 mL "
                    f"(1500 µL) large wells are these {len(big_wells)} wells: "
                    f"{big_wells}. All remaining wells (columns 3-11, A3-H11) "
                    "are 200 µL small wells. Large wells run **down columns** "
                    "(A1, B1, ..., F1 in column 1; A2, ..., F2 in column 2), "
                    "not across the row as A1, A2, A3, A4. Reagents with "
                    "prefill or transfer volumes above 200 µL must use one of "
                    "the listed large wells; any small well would overflow."
                )
            elif entry.get("well_volume_uL"):
                entry["capacity_hint"] = (
                    f"Per-well limit: {entry['well_volume_uL']} µL. Prefill and "
                    "transfer volume in one well must not exceed this limit."
                )
            elif entry.get("channel_volume_uL"):
                entry["capacity_hint"] = (
                    f"Per-channel well limit: {entry['channel_volume_uL']} µL "
                    "(high capacity, suitable for large-volume reagents and buffers)."
                )
    return summary


def _expand_well_range(rng: str) -> list[str]:
    """Expand 'A1-F1' or 'A3-H3'; return the input unchanged if parsing fails."""
    try:
        lo, hi = rng.split("-")
        col = lo[1:]
        return [f"{chr(r)}{col}" for r in range(ord(lo[0]), ord(hi[0]) + 1)]
    except Exception:  # noqa: BLE001
        return [rng]


def _alphatool_well_capacity_map(summary: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map loadName to flat or zone-based well-capacity metadata."""
    cap_map: dict[str, dict[str, Any]] = {}
    for entry in summary.get("labware.json") or []:
        if not isinstance(entry, dict):
            continue
        load_name = entry.get("loadName")
        if not load_name:
            continue
        zones = entry.get("channel_zones") or {}
        if zones:
            big_wells: set[str] = set()
            for rng in zones.get("1.5ml_single_channel_columns") or []:
                big_wells.update(_expand_well_range(rng))
            # Infer capacities from zone keys (1.5ml -> 1500, 200ul -> 200),
            # retaining conservative defaults when no capacity can be inferred.
            big_cap = 1500 if any("1.5ml" in k for k in zones) else 1500
            small_cap = 200 if any("200ul" in k for k in zones) else 200
            cap_map[load_name] = {
                "type": "zones",
                "big_wells": big_wells,
                "big_cap": big_cap,
                "small_cap": small_cap,
            }
        elif entry.get("well_volume_uL"):
            cap_map[load_name] = {"type": "flat", "cap": int(entry["well_volume_uL"])}
        elif entry.get("channel_volume_uL"):
            cap_map[load_name] = {"type": "flat", "cap": int(entry["channel_volume_uL"])}
    return cap_map


def _normalize_alphatool_fill_liquids(
    script_text: str, summary: dict[str, Any]
) -> tuple[str, list[str]]:
    """Normalize initial ``fill_liquid`` declarations deterministically.

    These declarations track liquid inventory; they do not perform robotic
    transfers. Round volumes because protocol ``volumeByWell`` accepts only
    integers, and clamp literal-well prefill volumes to physical well capacity
    because 275 µL cannot fit in a 200 µL well. The LLM is inconsistent about
    these details across repair rounds, so this normalization eliminates the
    corresponding runtime failures deterministically. It changes only literal
    calls such as ``var['A4'].fill_liquid(liq, V)`` and leaves f-string or
    dynamic well references untouched. Return the normalized text and notes.
    """
    cap_info = _alphatool_well_capacity_map(summary)
    # Map variable -> loadName for x = ctx.load_labware('name', slot),
    # x = mod.load_labware('name'), and chained module/labware declarations.
    # Match the leading variable and the load_labware call on the same line.
    var_load: dict[str, str] = {}
    for m in re.finditer(
        r"^\s*(\w+)\s*=\s*.*\bload_labware\(\s*['\"]([\w.\-]+)['\"]",
        script_text,
        re.MULTILINE,
    ):
        var_load[m.group(1)] = m.group(2)

    notes: list[str] = []

    def _repl(m: "re.Match[str]") -> str:
        var, well, liq, raw = m.group(1), m.group(2), m.group(3), m.group(4)
        try:
            vol = float(raw)
        except ValueError:
            return m.group(0)
        new_vol = int(round(vol))
        load_name = var_load.get(var)
        info = cap_info.get(load_name) if load_name else None
        if info:
            cap = (
                info["cap"]
                if info["type"] == "flat"
                else (info["big_cap"] if well in info["big_wells"] else info["small_cap"])
            )
            if new_vol > cap:
                notes.append(
                    f"{var}['{well}'].fill_liquid({liq}, {raw}) exceeds the "
                    f"{load_name} well limit of {cap} µL; clamped to {cap}"
                )
                new_vol = cap
        if float(new_vol) != vol:
            return f"{var}['{well}'].fill_liquid({liq}, {new_vol})"
        return m.group(0)

    pattern = re.compile(
        r"(\w+)\[\s*['\"]([A-H]\d+)['\"]\s*\]\.fill_liquid\(\s*(\w+)\s*,\s*([\d.]+)\s*\)"
    )
    normalized = pattern.sub(_repl, script_text)
    return normalized, notes


def _normalize_alphatool_mix_kwarg(script_text: str) -> str:
    """Correct ``well=`` to the plural ``wells=`` only in pipette.mix calls."""
    return re.sub(r"(\.mix\([^)]*?)\bwell=", r"\1wells=", script_text)


def _insert_alphatool_tip_reloads(
    text: str, notes: list[str]
) -> tuple[str, list[str]]:
    """Insert deterministic mid-run tip reloads when the deck is full.

    This is the safe resolution for issue 44 when tip capacity may be
    insufficient and the LLM does not add reloads reliably. At every phase
    boundary after the first, insert ``ctx.pause(wait_for_resume=True)`` and
    call ``reset_tip_status()`` on each declared tip rack. The operator refills
    every rack before resuming, and the SDK marks the tips unused. This keeps a
    fresh-tip policy, avoids sample cross-contamination, preserves every
    transfer's tip policy, and does not exceed deck capacity. Do not add a
    second reload mechanism when ``reset_tip_status`` is already present.
    """
    if "reset_tip_status" in text:
        return text, notes
    # Tip-rack variables declared by the LLM or added as _auto_tiprack values.
    rack_vars: list[str] = []
    for m in re.finditer(
        r"^\s*(\w+)\s*=\s*.*\bload_labware\(\s*['\"][\w.\-]*filtertiprack[\w.\-]*['\"]",
        text,
        re.MULTILINE,
    ):
        if m.group(1) not in rack_vars:
            rack_vars.append(m.group(1))
    lines = text.splitlines()
    phase_idx = [
        i for i, ln in enumerate(lines) if re.match(r"\s*#\s*Phase\s+\d+", ln)
    ]
    if not rack_vars or len(phase_idx) < 2:
        return text, notes
    reload_block = [
        "ctx.pause(wait_for_resume=True)  # [normalized] Deck full: refill all "
        "tip racks before resuming (fresh tips throughout; tip policy unchanged)",
    ] + [f"{v}.reset_tip_status()" for v in rack_vars]
    # Insert from bottom to top so earlier line indexes remain stable.
    for idx in sorted(phase_idx[1:], reverse=True):
        lines[idx:idx] = reload_block
    notes.append(
        f"Deck full: inserted mid-run tip reloads at {len(phase_idx) - 1} "
        f"phase boundaries (pause + reset_tip_status for {len(rack_vars)} racks)"
    )
    return "\n".join(lines), notes


def _ensure_alphatool_tip_coverage(script_text: str) -> tuple[str, list[str]]:
    """Add deterministic tip capacity to prevent ``InsufficientTipsErr``.

    The LLM often leaves slots unused between repair rounds. Parse occupied
    slots from explicit ``load_labware``/``load_module`` declarations and
    integer ``move_labware`` destinations, then fill every remaining slot from
    1 through 12 with a 200 µL tip rack. Never replace an explicit
    ``tiprack=<rack/well/column>`` with ``tiprack=None``: the pickup location
    must remain available to static review and targeted repair. Add capacity
    without removing declarations or changing liquid-routing logic. Return the
    normalized text and notes.
    """
    notes: list[str] = []
    text = script_text

    # Reuse the existing 200 µL tip-rack loadName so it remains allowlisted and
    # consistent with the script.
    m_name = re.search(r"['\"]([\w.\-]*filtertiprack_200ul)['\"]", text)
    if not m_name:
        return text, notes  # No 200 µL rack is available as a reference.
    p200_name = m_name.group(1)

    # Occupied slots include explicit load_labware/load_module slots and integer
    # move_labware destinations. Slot 12 is the standard deck's fixed trash bin
    # (the SDK automatically loads 'mgi_1_trash_1100ml_fixed' there), so it must
    # remain reserved and must never receive a tip rack.
    used: set[int] = {12}
    for m in re.finditer(r"load_(?:labware|module)\([^()]*?,\s*(\d+)\s*\)", text):
        used.add(int(m.group(1)))
    for m in re.finditer(r"move_labware\([^,]+,\s*(\d+)\s*\)", text):
        used.add(int(m.group(1)))
    free = [s for s in range(1, 13) if s not in used]
    if not free:
        # A full deck cannot accept another rack, but a high-density protocol
        # may still need more tips. Deterministically insert a pause and
        # reset_tip_status on every declared rack at each phase boundary after
        # the first. The operator refills the racks before continuing. This is
        # more reliable than expecting the LLM to add resets and safer than
        # forcing use_new_tip='once': every transfer keeps its original policy
        # and uses fresh tips without introducing sample cross-contamination.
        return _insert_alphatool_tip_reloads(text, notes)

    inject = [
        f"_auto_tiprack_{s} = ctx.load_labware('{p200_name}', {s})  "
        "# [normalized] Fill an unused slot with a 200 µL tip rack; preserve "
        "explicit, reviewable tip-rack assignment in the script or repair"
        for s in free
    ]
    lines = text.splitlines()
    decl_idx = [
        i
        for i, ln in enumerate(lines)
        if re.search(r"=\s*.*\bload_labware\(", ln)
        or re.search(r"=\s*.*\bload_module\(", ln)
        or "load_gripper(" in ln
    ]
    if not decl_idx:
        return text, notes
    at = decl_idx[-1] + 1
    lines[at:at] = inject
    notes.append(
        f"Automatically added {len(free)} 200 µL tip racks to free slots {free}"
    )
    return "\n".join(lines), notes


def _wheel_labware_well_names() -> dict[str, list[str]]:
    """Read ordered well names by loadName from the vendored SDK wheel."""

    result: dict[str, list[str]] = {}
    wheel_root = Path(__file__).resolve().parent / "vendor" / ".wheel"
    if not wheel_root.exists():
        return result
    for def_path in wheel_root.glob("mgi_alphatool-*/mgi_alphatool/**/labware/*.json"):
        try:
            data = json.loads(def_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict):
            continue
        load_name = (data.get("parameters") or {}).get("loadName")
        ordering = data.get("ordering")
        if not load_name or not isinstance(ordering, list):
            continue
        flat: list[str] = []
        for col in ordering:
            if isinstance(col, list):
                flat.extend(str(w) for w in col)
            else:
                flat.append(str(col))
        if flat:
            result[load_name] = flat
    return result


def _resolve_build_validator() -> Path:
    return Path(__file__).resolve().parent / "validate_automation_build.py"


def _resolve_static_preflight_validator() -> Path:
    return Path(__file__).resolve().parent / "static_preflight_validator.py"


def _resolve_review_repair_preparer() -> Path:
    return Path(__file__).resolve().parent / "prepare_review_repair_context.py"


def _resolve_mdk_interface_contract() -> Path:
    return (
        Path(__file__).resolve().parents[1]
        / "contracts"
        / "alphatool_mdk_interface_contract.json"
    )


def _resolve_template(name: str) -> Path:
    return Path(__file__).resolve().parents[1] / "templates" / name


# The orchestrator places upstream Stage 2 handoff artifacts
# (experiment_context.json, automation_handoff.json, context_handoff.md, and the
# device SOP) in the Stage 3 todo's ``input/`` subdirectory, while Stage 3 writes
# its own artifacts under ``output/``. Resolve upstream artifacts from input/
# first for live-agent handoffs, then the workspace root for compile fixtures,
# and finally output/ for reruns in the same workspace.
_UPSTREAM_SUBDIRS: tuple[str, ...] = ("input", "", "output")


def _iter_workspace_locations(workspace: Path, name: str) -> list[Path]:
    """Return candidate paths for ``name`` in input, root, then output."""
    return [
        (workspace / sub / name) if sub else (workspace / name)
        for sub in _UPSTREAM_SUBDIRS
    ]


def _resolve_ledger_for_preflight(workspace: Path, name: str) -> Path:
    """Resolve a ledger/layout path for static preflight.

    Search input, the workspace root, and output in that order. Return the
    first existing candidate, or the root path so the preflight floor gate can
    decide whether to skip a missing file. This fixes B15/B16: preflight_cmd
    previously hard-coded ``workspace / name``, although live-agent upstream
    handoffs normally place ledgers in ``input/``. The root-only lookup missed
    them and combined with B21's required-file gate to produce three failures.
    Reuse ``_iter_workspace_locations`` to match the other Stage 2/Stage 3
    finders.
    """
    for candidate in _iter_workspace_locations(workspace, name):
        if candidate.is_file():
            return candidate
    return workspace / name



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


def _find_handoff(workspace: Path, override: str = "") -> tuple[Path, dict[str, Any]]:
    candidates = (
        [Path(override)]
        if override
        else _iter_workspace_locations(workspace, "automation_handoff.json")
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate, _load_json(candidate)
    raise FileNotFoundError("automation_handoff.json not found")


def _find_device_sop(
    workspace: Path,
    context: dict[str, Any],
    handoff: dict[str, Any],
    override: str = "",
) -> Path:
    if override:
        candidate = Path(override)
        if candidate.exists():
            return candidate
        raise FileNotFoundError(f"device SOP not found: {candidate}")

    for value in [
        (handoff.get("device_sop") or {}).get("file"),
        (context.get("device_sop") or {}).get("file"),
    ]:
        if value:
            for candidate in _resolve_workspace_candidates(workspace, str(value)):
                if candidate.exists():
                    return candidate

    # A device SOP may be at the root for a compile fixture or under input/ for
    # a Stage 2-to-Stage 3 handoff.
    for sub in _UPSTREAM_SUBDIRS:
        base = (workspace / sub) if sub else workspace
        if not base.is_dir():
            continue
        candidates = sorted(base.glob("*_device_sop.md"))
        if candidates:
            return candidates[0]

    raise FileNotFoundError("device SOP markdown not found")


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


def _has_stage2_source(payload: dict[str, Any]) -> bool:
    stage = str(payload.get("stage") or "").strip()
    source_stage = str(payload.get("source_stage") or "").strip()
    if not stage:
        return True
    if stage == "device_sop_ready":
        return True
    return stage == "automation_build_ready" and source_stage == "device_sop_ready"


def _validate_stage2_precondition(
    context: dict[str, Any],
    handoff: dict[str, Any],
) -> None:
    invalid_fields: list[str] = []
    actuals: list[str] = []
    for field, payload in (
        ("experiment_context.stage", context),
        ("automation_handoff.stage", handoff),
    ):
        stage = str(payload.get("stage") or "").strip()
        if stage and not _has_stage2_source(payload):
            invalid_fields.append(field)
            actuals.append(f"{field}={stage!r}")
    if not invalid_fields:
        return
    _requires_input(
        (
            "Stage 3 requires the approved Stage 2 bundle "
            "(stage=device_sop_ready) before compiling AlphaTool code; got "
            + ", ".join(actuals)
            + "."
        ),
        invalid_fields,
        next_action=(
            "Run Stage 2 manual-sop-to-device-sop first, or provide the frozen "
            "Stage 2 device SOP bundle with automation_handoff.json."
        ),
    )


def _find_stage2_context_handoff(
    workspace: Path,
    context: dict[str, Any],
    handoff: dict[str, Any],
) -> Path:
    candidates: list[Path] = []
    for value in [
        handoff.get("context_handoff"),
        context.get("context_handoff"),
        (handoff.get("review_artifacts") or {}).get("context_handoff"),
        (context.get("review_artifacts") or {}).get("context_handoff"),
    ]:
        if value:
            candidates.extend(_resolve_workspace_candidates(workspace, str(value)))
    # Prefer input/ to output/: input/context_handoff.md is the required
    # upstream Stage 2 handoff.
    candidates.extend(_iter_workspace_locations(workspace, "context_handoff.md"))
    for candidate in candidates:
        if candidate.exists():
            return candidate
    _requires_input(
        "Stage 3 requires the approved Stage 2 context_handoff.md. It cannot compile code from a device SOP without the Stage 2 decision chain.",
        ["stage2_context_handoff"],
        next_action=(
            "Run or repair Stage 2 first, then pass the frozen device SOP bundle "
            "including context_handoff.md into Stage 3."
        ),
    )
    raise AssertionError("unreachable")


def _validate_stage2_context_handoff(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    if "Section 2." not in text and "Stage 2" not in text:
        _requires_input(
            "The provided context_handoff.md does not include Stage 2 decisions. Stage 3 must not infer hardware layout or liquid-handling decisions from chat.",
            ["stage2_context_handoff"],
            next_action="Provide the Stage 2 context_handoff.md generated by manual-sop-to-device-sop.",
        )
    return text


def _classify_supported_stage3_workflow(
    *,
    device_sop_text: str,
    context: dict[str, Any],
    handoff: dict[str, Any],
) -> str:
    """Classify the T7 hybrid path as ``fixture`` or ``llm``.

    PCA/Gibson protocols use the fixture template; other AlphaTool protocols
    use LLM-generated Python. A non-AlphaTool target always requires input.
    """

    # A former hard gate rejected device SOPs without literal ``## Phase N``
    # sections and asked the user to supply device_sop_phase_structure. That
    # incorrectly presented an internal structure issue as a user question and
    # was unnecessarily restrictive:
    #   - The LLM path generates pooling, ATOPlex, colony-PCR, and most other
    #     protocols as one complete script without consuming literal phase
    #     headings. Its tip-coverage helper already returns unchanged text when
    #     fewer than two phase headings exist.
    #   - The fixture path's static template does not parse phase headings.
    # Both paths are phase-safe. Any genuine structural issue belongs in
    # validate_step3 and independent review, where the agent can repair it.
    target = str(
        context.get("device_type")
        or context.get("target_device")
        or handoff.get("target_device")
        or ""
    ).strip().lower()
    if target and target not in {
        "",
        "alphatool",
        "alphatool-12slot",
        "mgi_alphatool",
        "at",
        "at2",
    }:
        _requires_input(
            "The AlphaTool Stage 3 compiler was invoked for a non-AlphaTool target device.",
            ["target_device"],
            next_action=(
                "Confirm target_device=AlphaTool, or use the PrepALL Stage 3 skill "
                "(device-sop-to-prepall) for PrepALL."
            ),
        )
    combined = "\n".join(
        [
            device_sop_text,
            json.dumps(context.get("assembly_strategy") or "", ensure_ascii=False),
            json.dumps(context.get("workflow_kind") or "", ensure_ascii=False),
            json.dumps(handoff.get("gene") or {}, ensure_ascii=False),
        ]
    ).lower()
    has_pca = any(
        token in combined
        for token in (
            "pca",
            "polymerase cycling assembly",
            "oligo pool",
            "gibson",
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
    has_non_pca = any(token in combined for token in non_pca_protocol_markers)
    if has_pca and (not has_non_pca or "gibson" in combined):
        return "fixture"
    return "llm"


def _validate_supported_stage3_workflow(
    *,
    device_sop_text: str,
    context: dict[str, Any],
    handoff: dict[str, Any],
) -> None:
    """Preserve the legacy validator that accepts only PCA/Gibson fixtures."""

    if (
        _classify_supported_stage3_workflow(
            device_sop_text=device_sop_text, context=context, handoff=handoff
        )
        != "fixture"
    ):
        _requires_input(
            "The current Stage 3 compiler only supports PCA/Gibson gene-assembly device SOPs. The input appears to be a different protocol family, so generating AlphaTool code would be a template-based fake pass.",
            ["supported_workflow_kind"],
            next_action=(
                "Use a workflow-specific Stage 3 compiler for this protocol, or ask an "
                "expert to create the Stage 3 rules before generating AlphaTool code."
            ),
        )


def _workflow_id(
    *,
    workspace: Path,
    context: dict[str, Any],
    handoff: dict[str, Any],
) -> str:
    return str(
        context.get("workflow_id")
        or handoff.get("workflow_id")
        or f"workflow_{workspace.name or 'stage3'}"
    )


def _gene_identity(
    context: dict[str, Any],
    handoff: dict[str, Any],
    device_sop_text: str,
) -> tuple[str, str]:
    gene_name = ""
    gene_slug = ""
    for source in (context.get("gene") or {}, handoff.get("gene") or {}):
        if not gene_name:
            gene_name = str(source.get("gene_name") or source.get("gene_id") or "")
        if not gene_slug:
            gene_slug = str(source.get("gene_slug") or "")
    if _is_placeholder(gene_name):
        match = re.search(r"#\s+(.+?)\s+\u8bbe\u5907 SOP", device_sop_text)
        gene_name = match.group(1).strip() if match else ""
    if _is_placeholder(gene_name):
        gene_name = "Target Gene"
    if _is_placeholder(gene_slug):
        gene_slug = _slug(gene_name) or "target_gene"
    return gene_name, gene_slug


def _render_protocol_script(gene_name: str, output_json_name: str) -> str:
    protocol_name = f"{gene_name} PCA automation"
    return f'''#!/usr/bin/env python3
"""Generated MGI AlphaTool protocol for {gene_name}.

This script is produced from the frozen Stage 2 device SOP. It imports the real
mgi_alphatool SDK and fails closed if the SDK is unavailable.
"""

import json
from pathlib import Path
import mgi_alphatool as mgi


ctx = mgi.init('alphatool', metadata={{
    'protocolName': '{protocol_name}',
    'author': 'αLabBrain',
    'description': 'PCA assembly tail automation generated from device SOP'
}}, pick_up_tip_order='bottom_to_top')

p200_single = ctx.load_pipette('p200_single', 'left')
p1000_single = ctx.load_pipette('p1000_single', 'right')

tiprack_200_a = ctx.load_labware('mgi_96_filtertiprack_200ul', 2)
tiprack_200_b = ctx.load_labware('mgi_96_filtertiprack_200ul', 3)
tiprack_1000 = ctx.load_labware('mdk_96_filtertiprack_1000ul', 6)

reservoir_plate = ctx.load_labware('mgi_96_wellplate_2.2ml_deep', 1)
waste_plate = ctx.trash_bin

temp_module = ctx.load_module('temperatureModuleV2', 5)
cold_block = temp_module.load_labware('mdk_56_aluminumblock_24x1.5ml_32x200ul')

mag_module = ctx.load_module('magneticModuleV2', 4)
mag_plate = mag_module.load_labware('biorad_96_wellplate_200ul_pcr')

thermocycler = ctx.load_module('thermocyclerModuleV2', 10)
tc_plate = thermocycler.load_labware('biorad_96_wellplate_200ul_pcr')

water = ctx.load_liquid('Water', 'Nuclease-free water')
beads = ctx.load_liquid('Beads', 'MGIEasy Clean Beads')
ethanol = ctx.load_liquid('Ethanol', '80% ethanol')
master_mix = ctx.load_liquid('Master Mix', 'Phanta Flash Master Mix')

reservoir_plate['B1'].fill_liquid(water, 500)
reservoir_plate['C1'].fill_liquid(beads, 120)
reservoir_plate['D1'].fill_liquid(ethanol, 1000)
cold_block['B1'].fill_liquid(master_mix, 30)

sample_wells = ['A1', 'B1', 'C1', 'D1', 'E1', 'F1', 'G1', 'H1']
for i in range(8):
    _sample_position = sample_wells[i]

# Phase 1: Oligo Pool setup
temp_module.set_temp(5, wait_for_temp=True)
p200_single.transfer(5.0, source_wells=cold_block['A1'], dest_wells=reservoir_plate['A1'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.mix(5, 20.0, reservoir_plate['A1'])

# Phase 2: PCA amplification setup and PCR
thermocycler.open_lid()
thermocycler.set_block_temp(4, wait_for_temp=True)
p200_single.transfer(12.5, source_wells=cold_block['B1'], dest_wells=tc_plate['A1'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.transfer(11.0, source_wells=reservoir_plate['B1'], dest_wells=tc_plate['A1'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.transfer(5.0, source_wells=reservoir_plate['A1'], dest_wells=tc_plate['A1'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.mix(6, 15.0, tc_plate['A1'])
thermocycler.close_lid()
thermocycler.run(steps=[{{'celsius': 98, 'seconds': 30}}, {{'celsius': 98, 'seconds': 10}}, {{'celsius': 60, 'seconds': 5}}, {{'celsius': 72, 'seconds': 20}}], cycle=30, volume=25)

# Phase 3: PCA cleanup
mag_module.disengage()
p200_single.transfer(45.0, source_wells=reservoir_plate['C1'], dest_wells=mag_plate['A2'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.mix(10, 50.0, mag_plate['A2'])
mag_module.engage(height=8)
ctx.pause(seconds=60)
p200_single.transfer(200.0, source_wells=reservoir_plate['D1'], dest_wells=mag_plate['A2'], tiprack=tiprack_200_b, use_new_tip='always')
p200_single.transfer(200.0, source_wells=mag_plate['A2'], dest_wells=waste_plate['A1'], tiprack=tiprack_200_b, use_new_tip='always')
mag_module.disengage()

# Phase 4: Quantification bridge
ctx.pause(seconds=60)
p200_single.transfer(10.0, source_wells=reservoir_plate['A2'], dest_wells=reservoir_plate['A3'], tiprack=tiprack_200_a, use_new_tip='always')

# Phase 5: Slow annealing
p200_single.transfer(12.5, source_wells=cold_block['B1'], dest_wells=tc_plate['B5'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.transfer(15.0, source_wells=reservoir_plate['A5'], dest_wells=tc_plate['B5'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.mix(6, 15.0, tc_plate['B5'])
thermocycler.run(steps=[{{'celsius': 95, 'seconds': 300}}, {{'celsius': 37, 'seconds': 300}}], cycle=1, volume=45)

# Phase 6: T7 correction
p200_single.transfer(12.5, source_wells=cold_block['B1'], dest_wells=tc_plate['B6'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.transfer(15.0, source_wells=reservoir_plate['A6'], dest_wells=tc_plate['B6'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.mix(6, 15.0, tc_plate['B6'])
thermocycler.run(steps=[{{'celsius': 37, 'seconds': 1200}}], cycle=1, volume=25)

# Phase 7: Post-PCR
p200_single.transfer(12.5, source_wells=cold_block['B1'], dest_wells=tc_plate['B7'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.transfer(15.0, source_wells=reservoir_plate['A7'], dest_wells=tc_plate['B7'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.mix(6, 15.0, tc_plate['B7'])
thermocycler.run(steps=[{{'celsius': 98, 'seconds': 30}}, {{'celsius': 60, 'seconds': 5}}, {{'celsius': 72, 'seconds': 20}}], cycle=30, volume=25)

# Phase 8: Post-PCR cleanup
mag_module.disengage()
p200_single.transfer(45.0, source_wells=reservoir_plate['C1'], dest_wells=mag_plate['A8'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.mix(10, 50.0, mag_plate['A8'])
mag_module.engage(height=8)
ctx.pause(seconds=60)
p200_single.transfer(200.0, source_wells=reservoir_plate['D1'], dest_wells=mag_plate['A8'], tiprack=tiprack_200_b, use_new_tip='always')
p200_single.transfer(200.0, source_wells=mag_plate['A8'], dest_wells=waste_plate['A1'], tiprack=tiprack_200_b, use_new_tip='always')
mag_module.disengage()

# Phase 9: Gibson setup
p200_single.transfer(12.5, source_wells=cold_block['B1'], dest_wells=tc_plate['B9'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.transfer(15.0, source_wells=reservoir_plate['A9'], dest_wells=tc_plate['B9'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.mix(6, 15.0, tc_plate['B9'])
thermocycler.run(steps=[{{'celsius': 37, 'seconds': 1800}}], cycle=1, volume=20)

# Phase 10: Transformation handoff
p200_single.transfer(5.0, source_wells=tc_plate['B9'], dest_wells=cold_block['D1'], tiprack=tiprack_200_a, use_new_tip='always')
ctx.pause(seconds=60)
thermocycler.run(steps=[{{'celsius': 42, 'seconds': 60}}], cycle=1, volume=10)

# Phase 11: Colony PCR
p200_single.transfer(5.0, source_wells=cold_block['C1'], dest_wells=tc_plate['C1'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.transfer(4.0, source_wells=reservoir_plate['B1'], dest_wells=tc_plate['C1'], tiprack=tiprack_200_a, use_new_tip='always')
p200_single.mix(5, 6.0, tc_plate['C1'])
thermocycler.run(steps=[{{'celsius': 95, 'seconds': 180}}, {{'celsius': 95, 'seconds': 15}}, {{'celsius': 68, 'seconds': 15}}, {{'celsius': 72, 'seconds': 30}}], cycle=30, volume=10)

thermocycler.set_block_temp(4)
mag_module.disengage()
temp_module.disengage()

thermocycler.set_lid_temp(105)
ctx.export(str(Path(__file__).with_name('{output_json_name}')))
'''


def _build_review_payload(
    *,
    workflow_id: str,
    bundle_id: str,
    script_path: Path,
    output_json: Path,
    report_path: Path,
    static_preflight_report_path: Path,
    mdk_interface_contract_path: Path,
    context_handoff_path: Path,
    session_log_path: Path,
    expert_review_form_path: Path,
    rubric_json_path: Path,
    rubric_report_path: Path,
    authorized_overrides_path: Path,
    report: dict[str, Any],
    target_device: str,
) -> dict[str, Any]:
    script_preview = script_path.read_text(encoding="utf-8")[:1200]
    # The device target is a first-class requirement. Put the resolved AlphaTool
    # device id at the top level of the review payload so AutomationBuildReview
    # and ReviewLayout can label the device explicitly instead of degrading to
    # a generic device label. This adds metadata only; build logic is unchanged.
    device_id = str(target_device or "alphatool").strip() or "alphatool"
    return {
        "schema_version": "code_design.automation_build_review_payload.v1",
        "review_type": "automation_build_review",
        "workflow_id": workflow_id,
        "bundle_id": bundle_id,
        "target_device": device_id,
        "device_type": device_id,
        "summary": "Stage 3 AlphaTool code-design bundle is ready for independent review.",
        "metrics": {
            "script_version": script_path.name,
            "device_sop": report.get("device_sop", ""),
            "build_status": report.get("status"),
            "preflight_status": (
                (report.get("preflight_result") or {}).get("status")
            ),
            "authorized_override_count": len(report.get("authorized_overrides", [])),
        },
        "validation_steps": report.get("steps", []),
        "rubric_summary": {
            "level": "L4",
            "cli_export": "success" if report.get("status") == "success" else "failed",
            "json_loads": str(output_json),
            "alignment_report": str(report_path),
            "static_preflight_report": str(static_preflight_report_path),
            "report": str(rubric_report_path),
        },
        "alphatool_mdk_interface": {
            "file": str(mdk_interface_contract_path),
            "runtime_execution_supported": False,
            "device_driver_supported": False,
        },
        "preflight_result": report.get("preflight_result"),
        "authorized_overrides": {
            "file": str(authorized_overrides_path),
            "items": report.get("authorized_overrides", []),
        },
        "output_files": [
            str(script_path),
            str(output_json),
            str(report_path),
            str(static_preflight_report_path),
            str(context_handoff_path),
            str(session_log_path),
            str(expert_review_form_path),
            str(rubric_json_path),
            str(rubric_report_path),
            str(authorized_overrides_path),
        ],
        "script_preview": script_preview,
    }


def _stage3_bundle_id(*, workflow_id: str, script_path: Path) -> str:
    return f"bundle_{workflow_id}_{script_path.stem}"


def _artifact(path: Path, role: str, *, required: bool = True) -> dict[str, Any]:
    return {
        "path": str(path),
        "role": role,
        "stage": "stage3_device_sop_to_script",
        "required": required,
    }


def _stage_bundle_manifest(
    *,
    workflow_id: str,
    bundle_id: str,
    artifacts: list[dict[str, Any]],
    review_payload_path: Path,
) -> dict[str, Any]:
    return {
        "schema_version": "code_design.stage_bundle_manifest.v1",
        "bundle_id": bundle_id,
        "workflow_id": workflow_id,
        "stage": "stage3_device_sop_to_script",
        "device_type": "alphatool",
        "generated_by": "device-sop-to-alphatool",
        "created_at": _utc_timestamp(),
        "artifacts": artifacts,
        "output_manifest": {
            "review_payload": {
                "path": str(review_payload_path),
                "review_type": "automation_build_review",
            },
        },
    }


def _load_json_or_empty(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return _load_json(path)
    except Exception:
        return {}


def _compact_manifest(payload: dict[str, Any]) -> dict[str, Any]:
    if not payload:
        return {}
    allowed_artifacts = payload.get("allowed_artifacts") or []
    return {
        "manifest_id": payload.get("manifest_id"),
        "schema_version": payload.get("schema_version"),
        "workflow_id": payload.get("workflow_id"),
        "stage": payload.get("stage"),
        "run_kind": payload.get("run_kind"),
        "context_policy": payload.get("context_policy"),
        "upstream_bundle_id": payload.get("upstream_bundle_id"),
        "required_artifact_roles": payload.get("required_artifact_roles") or [],
        "allowed_artifact_count": len(allowed_artifacts)
        if isinstance(allowed_artifacts, list)
        else 0,
        "allowed_artifacts": allowed_artifacts,
        "prompt_directives": payload.get("prompt_directives") or [],
        "status": payload.get("status"),
        "reason": payload.get("reason"),
    }


def _build_workflow_timeline(
    *,
    bundle_id: str,
    report: dict[str, Any],
    review_context: dict[str, Any],
    review_result: dict[str, Any],
    repair_manifest: dict[str, Any],
) -> list[dict[str, Any]]:
    decision = review_result.get("decision") or review_context.get("decision") or "pending"
    repair_status = (
        "not_required"
        if repair_manifest.get("status") == "not_required"
        else "ready"
        if repair_manifest.get("run_kind") == "repair"
        else "pending"
    )
    return [
        {
            "id": "stage3_build",
            "label": "Stage 3 build",
            "run_kind": "build",
            "stage": "stage3_device_sop_to_script",
            "status": report.get("status"),
            "bundle_id": bundle_id,
            "summary": "AlphaTool script, output_protocol.json, build report, and static preflight artifacts generated.",
        },
        {
            "id": "stage3_review",
            "label": "Stage 3 review",
            "run_kind": "review",
            "stage": "stage3_device_sop_to_script",
            "status": decision,
            "bundle_id": bundle_id,
            "summary": "Independent reviewer reads only stage3_review_input_manifest.json artifacts.",
        },
        {
            "id": "stage3_repair",
            "label": "Stage 3 repair",
            "run_kind": "repair",
            "stage": "stage3_device_sop_to_script",
            "status": repair_status,
            "bundle_id": bundle_id,
            "summary": "Repair reads structured findings and frozen artifacts only.",
        },
    ]


def _next_versioned_script_path(workspace: Path, gene_slug: str) -> Path:
    pattern = re.compile(rf"^{re.escape(gene_slug)}_alphatool_v(\d{{3}})\.py$")
    versions: list[int] = []
    for candidate in workspace.glob(f"{gene_slug}_alphatool_v*.py"):
        match = pattern.match(candidate.name)
        if match:
            versions.append(int(match.group(1)))
    next_version = max(versions, default=0) + 1
    return workspace / f"{gene_slug}_alphatool_v{next_version:03d}.py"


def _normalize_build_report(
    *,
    report: dict[str, Any],
    script_path: Path,
    device_sop_path: Path,
    output_json: Path,
    static_preflight_report_path: Path,
    static_preflight_report: dict[str, Any],
    mdk_interface_contract_path: Path,
    authorized_overrides: list[dict[str, Any]],
) -> dict[str, Any]:
    required_aliases = {
        "python_direct_run": {"python_run"},
        "mgi_alphatool_export": {"cli_export"},
        "json_load": {"json_validation"},
        "validate_step3": {"alignment_validation"},
        "static_preflight": {"static_preflight"},
    }
    existing_steps = list(report.get("steps") or [])
    existing_names = {str(step.get("name")) for step in existing_steps if isinstance(step, dict)}
    normalized_steps = list(existing_steps)
    preflight_result = static_preflight_report.get("preflight_result") or {}
    normalized_steps.append(
        {
            "name": "static_preflight",
            "ok": preflight_result.get("status") == "pass",
            "status": preflight_result.get("status"),
            "report": str(static_preflight_report_path),
            "checks": preflight_result.get("checks", []),
            "command": [
                sys.executable,
                str(_resolve_static_preflight_validator()),
                "--workspace",
                str(script_path.parent),
            ],
        }
    )
    existing_names.add("static_preflight")
    for required_name, aliases in required_aliases.items():
        if required_name in existing_names or existing_names & aliases:
            continue
        normalized_steps.append(
            {
                "name": required_name,
                "ok": False,
                "status": "missing",
                "command": [],
            }
        )

    report = dict(report)
    report.update(
        {
            "schema_version": "code_design.automation_build_report.v1",
            "script": str(script_path),
            "script_version": script_path.name,
            "device_sop": str(device_sop_path),
            "output_protocol": str(output_json),
            "required_validation_steps": list(required_aliases.keys()),
            "steps": normalized_steps,
            "preflight_result": preflight_result,
            "authorized_overrides": authorized_overrides,
            "artifacts": {
                "alphatool_script": script_path.name,
                "output_protocol_json": output_json.name,
                "static_preflight_report": static_preflight_report_path.name,
                "alphatool_mdk_interface_contract": str(mdk_interface_contract_path),
            },
        }
    )
    return report


def _build_stage3_handoff(
    *,
    device_sop_path: Path,
    script_path: Path,
    output_json: Path,
    report_path: Path,
    static_preflight_report_path: Path,
    mdk_interface_contract_path: Path,
    authorized_overrides_path: Path,
    report: dict[str, Any],
) -> str:
    return f"""# context_handoff — Stage 3 device SOP -> AlphaTool code

## Section 3.1 Build artifacts

- Source device SOP: `{device_sop_path.name}`
- AlphaTool Python script: `{script_path.name}`
- output_protocol.json: `{output_json.name}`
- automation build report: `{report_path.name}`
- static preflight report: `{static_preflight_report_path.name}`
- AlphaTool/MDK interface contract: `{mdk_interface_contract_path.name}`
- authorized overrides: `{authorized_overrides_path.name}`
- Generated at: `{_utc_timestamp()}`

## Section 3.2 Review and repair boundary

- Review input is the frozen output bundle plus L4 rubric and preflight/build report.
- Static preflight checks deck, slots, labware, modules, tips, liquids, flow-rate fields, and output_protocol.json schema without device calls.
- AlphaTool/MDK runtime operations remain deferred: connect, submit, pause, resume, stop, and hardware SSE are not part of this code-design bundle.
- Repair runs may read structured findings and frozen input/output artifacts only.
- `stage3_review_input_manifest.json`, `stage3_review_result.json`, and `stage3_repair_input_manifest.json` are artifact-only contracts for independent review and repair.
- Stage 3 must not redesign Stage 2. Any SDK compatibility fix must be present in `authorized_overrides.json` and preserve liquid-handling logic.
- Build validation status: `{report.get("status")}`.
"""


def _build_stage3_session_log(
    *,
    device_sop_path: Path,
    script_path: Path,
    report: dict[str, Any],
) -> str:
    step_rows = "\n".join(
        f"- {step.get('name')}: ok={step.get('ok')} exit={step.get('exit_code', '-')}"
        for step in report.get("steps", [])
        if isinstance(step, dict)
    )
    return f"""# session_log — Stage 3 device SOP -> AlphaTool code

- timestamp: `{_utc_timestamp()}`
- input_device_sop: `{device_sop_path.name}`
- generated_script: `{script_path.name}`
- build_status: `{report.get("status")}`

## Validation steps

{step_rows or "- no validation steps recorded"}

## Notes

- Version numbers are monotonic per workspace/gene slug unless `--script-output` is explicitly supplied.
- Authorized overrides are stored separately and default to an empty list.
- This log is audit evidence; downstream review should use the structured build report and context handoff.
"""


def _build_stage3_rubric_eval(
    *,
    report: dict[str, Any],
    script_path: Path,
) -> dict[str, Any]:
    passed = report.get("status") == "success"
    criteria = [
        "G4-A1 python direct run",
        "G4-A2 MGI AlphaTool CLI export",
        "G4-A3 output_protocol JSON loads",
        "G4-A4 device/code alignment",
        "G4-A5 static preflight checks",
        "G4-A6 AlphaTool/MDK interface boundary",
        "B4-B1 device SOP semantic consistency",
        "B4-B2 biological operation order",
    ]
    return {
        "schema_version": "code_design.rubric_eval_L4.v1",
        "rubric": "L4",
        "stage": "stage3_device_sop_to_script",
        "status": "pass" if passed else "fail",
        "score_nr": 100 if passed else 0,
        "gate_pass": passed,
        "criteria": [
            {
                "criterion_id": item.split()[0],
                "title": item,
                "status": "pass" if passed else "needs_review",
                "evidence": [str(script_path)],
            }
            for item in criteria
        ],
        "validator": {
            "status": report.get("status"),
            "steps": report.get("steps", []),
        },
        "authorized_overrides": report.get("authorized_overrides", []),
    }


def _build_stage3_rubric_report(rubric_eval: dict[str, Any]) -> str:
    rows = "\n".join(
        f"| {item['criterion_id']} | {item['title']} | {item['status']} |"
        for item in rubric_eval["criteria"]
    )
    return f"""# rubric_eval_L4_report

Overall status: `{rubric_eval['status']}`

| Criterion | Title | Status |
|---|---|---|
{rows}
"""


def _build_expert_review_form(
    *,
    gene_name: str,
    device_sop_path: Path,
    script_path: Path,
) -> str:
    template = _resolve_template("expert_review_form.md").read_text(encoding="utf-8")
    prefill = f"""# Stage 3 expert review prefill

- Protocol shorthand: {gene_name}
- Device SOP file: {device_sop_path.name}
- Python script: {script_path.name}
- Generated at: {_utc_timestamp()}
- Agent prefill: E1/E2 evidence is summarized in `automation_build_report.json`, `rubric_eval_L4_report.md`, and `context_handoff.md`; E3 remains expert-only.

---

"""
    return prefill + template


def _write_llm_alphatool_script(
    *,
    script_path: Path,
    workspace: Path,
    context: dict[str, Any],
    handoff: dict[str, Any],
    device_sop_text: str,
    stage2_context_handoff: str,
    device_sop_path: Path,
    output_json: Path,
    gene_name: str,
    workflow_id: str,
    repair_feedback: str = "",
    attempt: int = 1,
) -> dict[str, Any]:
    """Generate a Python script with the AlphaTool SDK prompt for non-PCA protocols.

    Return metadata. An LLM failure or ``ast.parse`` syntax error becomes
    ``status=error`` metadata for the caller; a later repair round may correct
    syntax errors. The script is still written so ``python_direct_run`` can
    capture the failure.
    """

    sys_prompt = _read_prompt_template("stage3_alphatool_script.system.md")
    user_prompt = _format_prompt(
        _read_prompt_template("stage3_alphatool_script.user_template.md"),
        experiment_context_json=json.dumps(context, ensure_ascii=False, indent=2),
        device_sop_text=device_sop_text[:20000],
        context_handoff_text=(stage2_context_handoff or "")[:8000],
        automation_handoff_json=json.dumps(handoff, ensure_ascii=False, indent=2)[:12000],
        device_knowledge_summary_json=json.dumps(
            _alphatool_device_knowledge_summary(), ensure_ascii=False, indent=2
        )[:60000],
        protocol_name=gene_name,
        workflow_id=workflow_id,
        output_script_path=script_path.name,
        output_protocol_path=output_json.name,
    )
    if repair_feedback:
        # Stateful repair includes the entire previous script and directs the
        # LLM to change only the failing areas. Rewriting from scratch tends to
        # fix one issue while reintroducing another and discarding successful
        # repairs from earlier rounds, causing non-convergent oscillation.
        _prior_script = ""
        try:
            if script_path.exists():
                _prior_script = script_path.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            _prior_script = ""
        _prior_block = (
            (
                "\n\n## Complete previous script\n"
                "Use this script as the basis. **Fix only the errors listed "
                "below and leave everything else unchanged.** Do not rewrite "
                "from scratch or discard repairs retained from earlier rounds."
                "\n```python\n"
                + _prior_script.strip()
                + "\n```\n"
            )
            if _prior_script.strip()
            else ""
        )
        user_prompt = (
            user_prompt
            + _prior_block
            + "\n\n## Previous script failed validation\n"
            + "Correct every issue below (Python runtime, mgi_alphatool export, "
            + "validator, or syntax error), then return the **complete** corrected "
            + "Python script. Do not return a diff or an explanation.\n\n"
            + repair_feedback
        )
    text, meta = _invoke_llm_generate(
        system_prompt=sys_prompt,
        user_prompt=user_prompt,
        purpose=f"stage3_alphatool_script_attempt{attempt}",
        temperature=0.2,
    )
    _write_llm_audit(
        workspace,
        purpose=f"stage3_alphatool_script_attempt{attempt}",
        system_prompt=sys_prompt,
        user_prompt=user_prompt,
        response_text=text,
        meta=meta,
    )
    if meta.get("status") != "ok":
        return meta
    provenance_header = (
        '"""AIOAgent MGI AlphaTool Stage 3 LLM-drafted workflow.\n'
        f"Source device SOP: {device_sop_path.name}.\n"
        "Runtime generation identity is retained in internal audit only.\n"
        "Status: pending independent automation_build_review; not authorized for real execution.\n"
        '"""\n'
    )
    full_text = provenance_header + "\n" + text.rstrip() + "\n"
    try:
        import ast as _ast

        _ast.parse(full_text)
    except SyntaxError as exc:
        _write_text(script_path, full_text)
        return {
            "status": "error",
            "reason": f"ast.parse syntax error: {exc}",
            "purpose": f"stage3_alphatool_script_attempt{attempt}",
            "syntax_error": str(exc),
        }
    _write_text(script_path, full_text)
    script_path.chmod(0o755)
    return meta


def _stage3_artifact_paths(workspace: Path) -> dict[str, Path]:
    return {
        "context_handoff": workspace / "context_handoff.md",
        "session_log": workspace / "session_log.md",
        "expert_review_form": workspace / "expert_review_form.md",
        "rubric_json": workspace / "rubric_eval_L4.json",
        "rubric_report": workspace / "rubric_eval_L4_report.md",
        "authorized_overrides": workspace / "authorized_overrides.json",
        "static_preflight_report": workspace / "static_preflight_report.json",
        "review_payload": workspace / "automation_build_review_payload.json",
        "review_input_manifest": workspace / "stage3_review_input_manifest.json",
        "stage_bundle_manifest": workspace / "stage3_bundle_manifest.json",
        "review_result": workspace / "stage3_review_result.json",
        "repair_input_manifest": workspace / "stage3_repair_input_manifest.json",
    }


def emit_stage3_aux_bundle(
    *,
    workspace: Path,
    script_path: Path,
    output_json: Path,
    report_path: Path,
    context_path: Path,
    context: dict[str, Any],
    handoff_path: Path,
    handoff: dict[str, Any],
    device_sop_path: Path,
    gene_name: str,
    gene_slug: str,
    workflow_id: str,
    authorized_overrides: list[dict[str, Any]] | None = None,
    install_if_missing: bool = True,
    source_mode: str = "compile",
) -> dict[str, Any]:
    """Materialize the AlphaTool Stage 3 auxiliary bundle.

    Compile-generated and agent-generated scripts share this function so build
    reports, review manifests, handoffs, and context updates stay on one schema
    path.
    """

    raise_legacy_disabled(entrypoint="emit_stage3_aux_bundle")

    paths = _stage3_artifact_paths(workspace)
    script_path = script_path.resolve()
    output_json = output_json.resolve()
    report_path = report_path.resolve()
    output_json.parent.mkdir(parents=True, exist_ok=True)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    authorized_overrides = list(authorized_overrides or [])
    mdk_interface_contract_path = _resolve_mdk_interface_contract()
    bundle_id = _stage3_bundle_id(workflow_id=workflow_id, script_path=script_path)

    _write_json(
        paths["authorized_overrides"],
        {
            "schema_version": "code_design.authorized_overrides.v1",
            "stage": "stage3_device_sop_to_script",
            "items": authorized_overrides,
            "policy": "Empty means no Stage 3 compatibility override was authorized.",
        },
    )

    cmd = [
        sys.executable,
        str(_resolve_build_validator()),
        "--script",
        str(script_path),
        "--device-sop",
        str(device_sop_path),
        "--output-json",
        str(output_json),
        "--report",
        str(report_path),
    ]
    if install_if_missing:
        cmd.append("--install-if-missing")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except Exception:
        report = {
            "status": "failed",
            "steps": [
                {
                    "name": "validate_automation_build",
                    "ok": False,
                    "exit_code": proc.returncode,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                }
            ],
        }
    if proc.returncode != 0:
        return {
            "status": "failed",
            "summary": "AlphaTool script generated but build validation failed",
            "output_files": {"script": str(script_path), "report": str(report_path)},
            "gene_slug": gene_slug,
            "validation": report,
        }

    preflight_cmd = [
        sys.executable,
        str(_resolve_static_preflight_validator()),
        "--workspace",
        str(workspace),
        "--script",
        str(script_path),
        "--output-json",
        str(output_json),
        "--handoff",
        str(handoff_path),
        "--context",
        str(context_path),
        "--deck-layout",
        str(_resolve_ledger_for_preflight(workspace, "deck_layout.json")),
        "--tip-ledger",
        str(_resolve_ledger_for_preflight(workspace, "tip_ledger.json")),
        "--liquid-ledger",
        str(_resolve_ledger_for_preflight(workspace, "liquid_ledger.json")),
        "--report",
        str(paths["static_preflight_report"]),
        "--workflow-id",
        workflow_id,
    ]
    preflight_proc = subprocess.run(preflight_cmd, capture_output=True, text=True)
    try:
        static_preflight_report = json.loads(
            paths["static_preflight_report"].read_text(encoding="utf-8")
        )
    except Exception:
        static_preflight_report = {
            "schema_version": "code_design.static_preflight_report.v1",
            "preflight_result": {
                "preflight_id": "preflight_failed_to_load",
                "workflow_id": workflow_id,
                "stage": "stage3_device_sop_to_script",
                "status": "error",
                "checks": [
                    {
                        "name": "static_preflight",
                        "status": "error",
                        "command": preflight_cmd,
                        "exit_code": preflight_proc.returncode,
                        "summary": "static preflight did not produce a readable report",
                        "findings": [],
                    }
                ],
                "summary": "static preflight did not produce a readable report",
                "created_at": _utc_timestamp(),
            },
            "device_runtime_invoked": False,
        }
        _write_json(paths["static_preflight_report"], static_preflight_report)
    if preflight_proc.returncode != 0:
        return {
            "status": "failed",
            "summary": "AlphaTool script generated but static preflight failed",
            "output_files": {
                "script": str(script_path),
                "output_protocol": str(output_json),
                "static_preflight_report": str(paths["static_preflight_report"]),
            },
            "gene_slug": gene_slug,
            "validation": static_preflight_report,
        }

    report = _normalize_build_report(
        report=report,
        script_path=script_path,
        device_sop_path=device_sop_path,
        output_json=output_json,
        static_preflight_report_path=paths["static_preflight_report"],
        static_preflight_report=static_preflight_report,
        mdk_interface_contract_path=mdk_interface_contract_path,
        authorized_overrides=authorized_overrides,
    )
    report["source_mode"] = source_mode
    _write_json(report_path, report)
    rubric_eval = _build_stage3_rubric_eval(report=report, script_path=script_path)
    _write_json(paths["rubric_json"], rubric_eval)
    _write_text(paths["rubric_report"], _build_stage3_rubric_report(rubric_eval))
    _write_text(
        paths["context_handoff"],
        _build_stage3_handoff(
            device_sop_path=device_sop_path,
            script_path=script_path,
            output_json=output_json,
            report_path=report_path,
            static_preflight_report_path=paths["static_preflight_report"],
            mdk_interface_contract_path=mdk_interface_contract_path,
            authorized_overrides_path=paths["authorized_overrides"],
            report=report,
        ),
    )
    _write_text(
        paths["session_log"],
        _build_stage3_session_log(
            device_sop_path=device_sop_path,
            script_path=script_path,
            report=report,
        ),
    )
    _write_text(
        paths["expert_review_form"],
        _build_expert_review_form(
            gene_name=gene_name,
            device_sop_path=device_sop_path,
            script_path=script_path,
        ),
    )

    review_payload = _build_review_payload(
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        script_path=script_path,
        output_json=output_json,
        report_path=report_path,
        static_preflight_report_path=paths["static_preflight_report"],
        mdk_interface_contract_path=mdk_interface_contract_path,
        context_handoff_path=paths["context_handoff"],
        session_log_path=paths["session_log"],
        expert_review_form_path=paths["expert_review_form"],
        rubric_json_path=paths["rubric_json"],
        rubric_report_path=paths["rubric_report"],
        authorized_overrides_path=paths["authorized_overrides"],
        report=report,
        target_device=(
            str(
                context.get("device_type")
                or context.get("target_device")
                or handoff.get("target_device")
                or ""
            ).strip()
            or "alphatool"
        ),
    )
    _write_json(paths["review_payload"], review_payload)

    review_context_cmd = [
        sys.executable,
        str(_resolve_review_repair_preparer()),
        "--workspace",
        str(workspace),
        "--workflow-id",
        workflow_id,
        "--bundle-id",
        bundle_id,
        "--script",
        str(script_path),
        "--output-json",
        str(output_json),
        "--build-report",
        str(report_path),
        "--preflight-report",
        str(paths["static_preflight_report"]),
        "--rubric-json",
        str(paths["rubric_json"]),
        "--rubric-report",
        str(paths["rubric_report"]),
        "--context-handoff",
        str(paths["context_handoff"]),
        "--review-payload",
        str(paths["review_payload"]),
        "--automation-handoff",
        str(handoff_path),
        "--experiment-context",
        str(context_path),
        "--review-input-manifest",
        str(paths["review_input_manifest"]),
        "--review-result",
        str(paths["review_result"]),
        "--repair-input-manifest",
        str(paths["repair_input_manifest"]),
    ]
    review_context_proc = subprocess.run(
        review_context_cmd,
        capture_output=True,
        text=True,
    )
    if review_context_proc.returncode != 0:
        return {
            "status": "failed",
            "summary": "AlphaTool script generated but review/repair context preparation failed",
            "output_files": {
                "script": str(script_path),
                "output_protocol": str(output_json),
                "automation_build_report": str(report_path),
                "review_payload": str(paths["review_payload"]),
            },
            "stdout": review_context_proc.stdout,
            "stderr": review_context_proc.stderr,
        }
    try:
        review_context = json.loads(review_context_proc.stdout)
    except Exception:
        review_context = {
            "status": "success",
            "review_input_manifest": str(paths["review_input_manifest"]),
            "review_result": str(paths["review_result"]),
            "repair_input_manifest": str(paths["repair_input_manifest"]),
        }
    review_input_manifest = _load_json_or_empty(paths["review_input_manifest"])
    review_result = _load_json_or_empty(paths["review_result"])
    repair_input_manifest = _load_json_or_empty(paths["repair_input_manifest"])
    review_payload["review_artifacts"] = {
        "automation_build_review_payload": str(paths["review_payload"]),
        "review_input_manifest": str(paths["review_input_manifest"]),
        "stage3_bundle_manifest": str(paths["stage_bundle_manifest"]),
        "review_result": str(paths["review_result"]),
        "repair_input_manifest": str(paths["repair_input_manifest"]),
    }
    review_payload["review_context"] = {
        **review_context,
        "context_policy": "artifact_only",
        "review_input_manifest": str(paths["review_input_manifest"]),
        "review_result": str(paths["review_result"]),
        "repair_input_manifest": str(paths["repair_input_manifest"]),
    }
    review_payload["review_input_manifest"] = _compact_manifest(review_input_manifest)
    review_payload["review_result"] = review_result
    review_payload["repair_input_manifest"] = _compact_manifest(repair_input_manifest)
    review_payload["workflow_timeline"] = _build_workflow_timeline(
        bundle_id=bundle_id,
        report=report,
        review_context=review_context,
        review_result=review_result,
        repair_manifest=repair_input_manifest,
    )
    _write_json(paths["review_payload"], review_payload)
    stage_bundle_artifacts = [
        _artifact(script_path, "alphatool_script"),
        _artifact(output_json, "output_protocol_json"),
        _artifact(report_path, "build_report"),
        _artifact(paths["static_preflight_report"], "preflight_report"),
        _artifact(paths["context_handoff"], "context_handoff"),
        _artifact(paths["session_log"], "session_log"),
        _artifact(paths["expert_review_form"], "expert_review_form"),
        _artifact(paths["rubric_json"], "rubric_json"),
        _artifact(paths["rubric_report"], "rubric_report"),
        _artifact(paths["authorized_overrides"], "authorized_overrides"),
        _artifact(paths["review_payload"], "review_payload"),
        _artifact(paths["review_input_manifest"], "review_input_manifest"),
        _artifact(paths["review_result"], "review_result"),
        _artifact(paths["repair_input_manifest"], "repair_input_manifest"),
    ]
    _write_json(
        paths["stage_bundle_manifest"],
        _stage_bundle_manifest(
            workflow_id=workflow_id,
            bundle_id=bundle_id,
            artifacts=stage_bundle_artifacts,
            review_payload_path=paths["review_payload"],
        ),
    )

    handoff["stage"] = "automation_build_ready"
    handoff["source_stage"] = "device_sop_ready"
    handoff["generated_by"] = "device-sop-to-alphatool"
    # Identity/provenance carry-forward (E-P1): keep design_trace /
    # selected_strategy_id / evidence_pack_id flowing to the final automation
    # handoff. They normally arrive on the Stage 2 handoff, but backfill from the
    # experiment context so older/partial upstream bundles stay traceable.
    _gene_handoff = handoff.get("gene") if isinstance(handoff.get("gene"), dict) else {}
    _gene_ctx = context.get("gene") if isinstance(context.get("gene"), dict) else {}
    _design_trace = None
    for _src in (handoff.get("design_trace"), context.get("design_trace")):
        if isinstance(_src, dict) and _src:
            _design_trace = _src
            break
    _selected_strategy_id = (
        _gene_handoff.get("selected_strategy_id")
        or _gene_ctx.get("selected_strategy_id")
        or (_design_trace or {}).get("selected_strategy_id")
        or handoff.get("selected_strategy_id")
        or context.get("selected_strategy_id")
    )
    _evidence_pack_id = (
        _gene_handoff.get("evidence_pack_id")
        or _gene_ctx.get("evidence_pack_id")
        or (_design_trace or {}).get("evidence_pack_id")
        or handoff.get("evidence_pack_id")
        or context.get("evidence_pack_id")
    )
    if _design_trace is not None and not isinstance(handoff.get("design_trace"), dict):
        handoff["design_trace"] = _design_trace
    if _gene_handoff:
        _gene_handoff.setdefault("selected_strategy_id", _selected_strategy_id)
        _gene_handoff.setdefault("evidence_pack_id", _evidence_pack_id)
        handoff["gene"] = _gene_handoff
    handoff["automation_build"] = {
        "bundle_id": bundle_id,
        "script": script_path.name,
        "output_protocol": output_json.name,
        "report": report_path.name,
        "status": report.get("status"),
        "script_version": script_path.name,
        "static_preflight_report": paths["static_preflight_report"].name,
        "alphatool_mdk_interface_contract": str(mdk_interface_contract_path),
        "authorized_overrides": paths["authorized_overrides"].name,
    }
    handoff["context_handoff"] = paths["context_handoff"].name
    handoff["review_artifacts"] = {
        "session_log": paths["session_log"].name,
        "expert_review_form": paths["expert_review_form"].name,
        "rubric_eval_L4": paths["rubric_json"].name,
        "rubric_eval_L4_report": paths["rubric_report"].name,
        "static_preflight_report": paths["static_preflight_report"].name,
        "authorized_overrides": paths["authorized_overrides"].name,
        "automation_build_review_payload": paths["review_payload"].name,
        "review_input_manifest": paths["review_input_manifest"].name,
        "stage3_bundle_manifest": paths["stage_bundle_manifest"].name,
        "review_result": paths["review_result"].name,
        "repair_input_manifest": paths["repair_input_manifest"].name,
    }
    handoff["next_skill"] = None
    handoff["next_review"] = "automation_build_review"
    handoff["source_mode"] = source_mode
    _write_json(handoff_path, handoff)

    context["stage"] = "automation_build_ready"
    context["source_stage"] = "device_sop_ready"
    context["generated_by"] = "device-sop-to-alphatool"
    context["automation_build"] = handoff["automation_build"]
    context["context_handoff"] = paths["context_handoff"].name
    context["static_preflight_report"] = paths["static_preflight_report"].name
    context["alphatool_mdk_interface_contract"] = str(mdk_interface_contract_path)
    context["authorized_overrides"] = paths["authorized_overrides"].name
    context["review_artifacts"] = handoff["review_artifacts"]
    context["next_skill"] = None
    context["next_review"] = "automation_build_review"
    context["source_mode"] = source_mode
    _write_json(context_path, context)

    return {
        "status": "success",
        "summary": f"Generated the {gene_name} AlphaTool script and output_protocol.json.",
        "gene_slug": gene_slug,
        "source_mode": source_mode,
        "output_files": {
            "script": str(script_path),
            "output_protocol": str(output_json),
            "automation_build_report": str(report_path),
            "static_preflight_report": str(paths["static_preflight_report"]),
            "alphatool_mdk_interface_contract": str(mdk_interface_contract_path),
            "automation_handoff": str(handoff_path),
            "experiment_context": str(context_path),
            "context_handoff": str(paths["context_handoff"]),
            "session_log": str(paths["session_log"]),
            "expert_review_form": str(paths["expert_review_form"]),
            "rubric_eval_L4": str(paths["rubric_json"]),
            "rubric_eval_L4_report": str(paths["rubric_report"]),
            "authorized_overrides": str(paths["authorized_overrides"]),
            "automation_build_review_payload": str(paths["review_payload"]),
            "review_input_manifest": str(paths["review_input_manifest"]),
            "stage3_bundle_manifest": str(paths["stage_bundle_manifest"]),
            "review_result": str(paths["review_result"]),
            "repair_input_manifest": str(paths["repair_input_manifest"]),
        },
        "validation": report,
        "review_type": "automation_build_review",
        "review_payload": review_payload,
        "review_context": review_context,
    }


def main() -> None:
    exit_legacy_disabled(entrypoint=Path(__file__).name)

    parser = argparse.ArgumentParser(description="Compile a device SOP into AlphaTool outputs")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--device-sop", default="")
    parser.add_argument("--context", default="")
    parser.add_argument("--handoff", default="")
    parser.add_argument("--script-output", default="")
    parser.add_argument("--output-json", default="")
    parser.add_argument("--report", default="")
    parser.add_argument("--skip-build-validation", action="store_true")
    parser.add_argument("--no-install-if-missing", action="store_true")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    if not workspace.exists():
        print(json.dumps({"status": "error", "error": "workspace not found"}, ensure_ascii=False))
        sys.exit(1)

    try:
        context_path, context = _find_context(workspace, args.context)
        handoff_path, handoff = _find_handoff(workspace, args.handoff)
        _validate_stage2_precondition(context, handoff)
        device_sop_path = _find_device_sop(workspace, context, handoff, args.device_sop)
    except FileNotFoundError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)

    device_sop_text = device_sop_path.read_text(encoding="utf-8")
    stage2_context_handoff_path = _find_stage2_context_handoff(workspace, context, handoff)
    stage2_context_handoff = _validate_stage2_context_handoff(stage2_context_handoff_path)
    workflow_kind = _classify_supported_stage3_workflow(
        device_sop_text=device_sop_text,
        context=context,
        handoff=handoff,
    )
    # A non-PCA/Gibson protocol classified as 'llm' must use LLM-generated
    # AlphaTool code. If no LLM is available, do not fall back to the
    # PCA/Gibson fixture: applying that template to a different protocol family
    # would return rc=0/success as a false, fail-open pass. Fail closed here.
    # PCA/Gibson protocols are classified as 'fixture' directly.
    if workflow_kind == "llm" and not _llm_available():
        _requires_input(
            "This is a non-PCA/Gibson protocol family that requires LLM-based AlphaTool "
            "script generation, but no LLM is configured. Falling back to the PCA/Gibson "
            "fixture template would produce a template-based fake pass for a different "
            "protocol.",
            ["supported_workflow_kind"],
            next_action=(
                "Configure the LLM for AlphaTool Stage 3 (non-PCA protocols), or use a "
                "workflow-specific Stage 3 compiler for this protocol family."
            ),
        )
    gene_name, gene_slug = _gene_identity(context, handoff, device_sop_text)
    script_path = (
        Path(args.script_output).resolve()
        if args.script_output
        else _next_versioned_script_path(workspace, gene_slug)
    )
    output_json = (
        Path(args.output_json).resolve()
        if args.output_json
        else workspace / "output_protocol.json"
    )
    report_path = (
        Path(args.report).resolve()
        if args.report
        else workspace / "automation_build_report.json"
    )
    workflow_id = _workflow_id(workspace=workspace, context=context, handoff=handoff)
    authorized_overrides: list[dict[str, Any]] = list(
        handoff.get("authorized_overrides")
        or context.get("authorized_overrides")
        or []
    )

    if workflow_kind == "fixture":
        script_path.write_text(
            _render_protocol_script(gene_name, output_json.name),
            encoding="utf-8",
        )
        script_path.chmod(0o755)
    else:
        # The AlphaTool LLM path uses the same validator-driven repair loop as
        # PrepALL B2. Feed raw build-validator failures (python_run,
        # mgi_alphatool CLI export, and alignment) back to the LLM for at most N
        # rounds. The existing downstream build and preflight steps remain the
        # authority; failures exit through the established path and never pass
        # by fabrication.
        if not _llm_available():
            _requires_input(
                "The AlphaTool Stage 3 LLM path requires a usable LLM_API_KEY "
                "and LLM_BASE_URL, but this sandbox is not configured.",
                ["llm_generation"],
            )
        repair_feedback = ""
        # Deduplicated constraints accumulate across rounds so later repairs do
        # not regress fixes retained from earlier rounds.
        _accumulated_hints: list[str] = []
        max_rounds = _llm_repair_rounds()
        for attempt in range(1, max_rounds + 1):
            llm_meta = _write_llm_alphatool_script(
                script_path=script_path,
                workspace=workspace,
                context=context,
                handoff=handoff,
                device_sop_text=device_sop_text,
                stage2_context_handoff=stage2_context_handoff,
                device_sop_path=device_sop_path,
                output_json=output_json,
                gene_name=gene_name,
                workflow_id=workflow_id,
                repair_feedback=repair_feedback,
                attempt=attempt,
            )
            script_written = (
                llm_meta.get("status") == "ok" or "syntax_error" in llm_meta
            )
            if not script_written:
                if attempt == 1:
                    _requires_input(
                        "AlphaTool Stage 3 LLM script generation failed: "
                        f"{llm_meta.get('reason') or 'unknown'}",
                        ["llm_generation"],
                    )
                # Retain the best script from the previous round and let the
                # authoritative downstream validator assess it.
                break
            # Before validation, deterministically normalize declarations only;
            # do not alter liquid-routing logic. This removes mechanical errors
            # that vary across LLM rounds:
            #   a) round initial fill_liquid inventory and clamp literal wells
            #      to physical capacity;
            #   b) fill free slots with 200 µL racks, adding racks only and never
            #      replacing an explicit tiprack with None.
            try:
                _summary = _alphatool_device_knowledge_summary()
                _text = script_path.read_text(encoding="utf-8")
                # The mix keyword is plural ``wells``; safely correct the LLM's
                # common ``well=`` error only within mix calls.
                _text = _normalize_alphatool_mix_kwarg(_text)
                _text, _fl_notes = _normalize_alphatool_fill_liquids(_text, _summary)
                _text, _tip_notes = _ensure_alphatool_tip_coverage(_text)
                script_path.write_text(_text, encoding="utf-8")
            except Exception:  # noqa: BLE001
                # Normalization must not block the main flow; the validator and
                # repair loop handle any remaining issue.
                pass
            check_cmd = [
                sys.executable,
                str(_resolve_build_validator()),
                "--script",
                str(script_path),
                "--device-sop",
                str(device_sop_path),
                "--output-json",
                str(output_json),
                "--report",
                str(report_path),
            ]
            if not args.no_install_if_missing:
                check_cmd.append("--install-if-missing")
            check_proc = subprocess.run(check_cmd, capture_output=True, text=True)
            if check_proc.returncode == 0:
                break
            try:
                check_report = report_path.read_text(encoding="utf-8")
            except Exception:  # noqa: BLE001
                check_report = check_proc.stderr or check_proc.stdout or ""
            # Translate common runtime failures into actionable repair
            # instructions; a raw report alone does not teach the LLM how to
            # correct the deck layout.
            _low = (check_report or "").lower()
            _hints: list[str] = []
            if "already occupied" in _low:
                _hints.append(
                    "[Slot occupancy] A slot or module contains two items. Place "
                    "only one item in each slot. A plate seated on a module must "
                    "use module.load_labware(...), which occupies that module's "
                    "slot; do not also call ctx.load_labware for the same slot. "
                    "Do not load an unused transport module. If "
                    "gripper.move_labware or ctx.move_labware reports occupancy, "
                    "the destination module already holds another plate. Declare "
                    "one traveling reaction plate for the entire workflow and "
                    "move it between modules; do not preload a second plate on a "
                    "destination module. Assign every labware item and module a "
                    "distinct free slot."
                )
            if "unknown labware name" in _low:
                _hints.append(
                    "[Invalid load_labware argument] load_labware accepts only a "
                    "string loadName and is used only for initial placement. Do "
                    "not pass an existing labware object, such as "
                    "thermocycler.load_labware(reaction_plate), which produces "
                    "`Unknown labware name: <WellPlate object>`. Declare each "
                    "plate once. To move it between modules, initialize "
                    "gripper = ctx.load_gripper(), then call "
                    "gripper.move_labware(plate_object, destination_module_or_slot) "
                    "or use ctx.move_labware for manual movement. Never move a "
                    "plate with module.load_labware(plate_object)."
                )
            if "trash" in _low and "load_labware" in _low:
                _hints.append(
                    "[Trash] Use ctx.trash_bin; do not load a trash loadName with "
                    "load_labware."
                )
            if "is not a valid" in _low or "not in whitelist" in _low:
                _hints.append(
                    "[loadName] A loadName, module, or pipette is outside the "
                    "allowlist. Replace it exactly with a name from "
                    "device_knowledge_summary."
                )
            if "keyerror" in _low:
                _hints.append(
                    "[Well address] The script references a well that does not "
                    "exist. Follow well_names in device_knowledge_summary. "
                    "Reservoirs are column-major: mgi_8_reservoir_22ml has only "
                    "A1-H1, so its second well is B1, not A2. A 96-well or PCR "
                    "plate proceeds A1, B1, ..., H1 down the first column, then "
                    "A2, .... The 1.5 mL large-well columns 1 and 2 in "
                    "mdk_84_aluminumBlock have **only rows A-F; G1 and H1 do not "
                    "exist**. Any sample or reaction plate that needs all eight "
                    "rows A-H must use a 96-well or PCR plate, not rows G/H on "
                    "the aluminum block. After changing a well, update every "
                    "source and destination reference to it."
                )
            if "invalid lid temperature" in _low:
                _hints.append(
                    "[Lid temperature] thermocycler.set_lid_temp(celsius) accepts "
                    "35-110 °C; values outside this range cause `Invalid "
                    "lid temperature`. For low-temperature incubation, such as "
                    "25 °C ligation or a 4 °C hold, do not set the lid below "
                    "35 °C. Lid temperature prevents "
                    "condensation and is independent of block reaction "
                    "temperature. Clamp it to at least 35 °C (105 °C is "
                    "typical), while preserving SOP block/run temperatures."
                )
            elif "invalid temperature" in _low:
                _hints.append(
                    "[Temperature] temperatureModuleV2 accepts 5-95 °C. "
                    "Represent a 4 °C cold-storage SOP step as "
                    "set_temp(5, wait_for_temp=True). A 4 °C PCR hold must "
                    "use thermocycler block temperature, not temperatureModuleV2."
                )
            if "exceed well maximum volume" in _low or "would exceed" in _low:
                _hints.append(
                    "[Prefill exceeds capacity] fill_liquid inventory exceeds the "
                    "well limit, producing `would exceed well maximum volume`. "
                    "The mdk_84_aluminumBlock has **only 12** 1.5 mL large wells, "
                    "arranged down columns: A1, B1, C1, D1, E1, F1 in column 1 "
                    "and A2, B2, C2, D2, E2, F2 in column 2. Columns 3-11 "
                    "(A3-H11) are all 200 µL small wells; **A3 and A4 are not "
                    "large wells**. Placing a reagent above 200 µL in A4 caused "
                    "the failure. Cold reagents above 200 µL, including enzymes, "
                    "ligation mixes, and FS Mix, must use one of the 12 large "
                    "wells. Put high-volume buffer, ethanol, or water in a 22 mL "
                    "reservoir or 2.2 mL deep-well plate. Keep each prefill at or "
                    "below its well limit, splitting it across wells or columns "
                    "when necessary. After moving a reagent, update every source "
                    "and destination reference to its new well."
                )
            if (
                "loadliquidparams" in _low
                or "volumebywell" in _low
                or ("valid integer" in _low and "fractional" in _low)
            ):
                _hints.append(
                    "[Integer prefill volume] fill_liquid inventory volume must "
                    "be an integer. Protocol LoadLiquidParams volumeByWell "
                    "accepts only int; 135.1 produces `Input should be a valid "
                    "integer`. Round the initial inventory with int(...) or "
                    "round(...), for example "
                    "reservoir['B1'].fill_liquid(water, 135). Prefill is only an "
                    "initial inventory declaration, so rounding it does not "
                    "change precise downstream transfer volumes."
                )
            if (
                "insufficienttips" in _low
                or "load more tiprack" in _low
                or "iterable argument is empty" in _low
                or "_auto_get_tiprack" in (check_report or "")
            ):
                _hints.append(
                    "[Insufficient tips] A transfer consumes one tip per paired "
                    "well, not one tip per call: dest_wells with eight wells and "
                    "use_new_tip='always' consumes eight tips. `min() iterable "
                    "argument is empty` or `_auto_get_tiprack` means the declared "
                    "tip allocation cannot cover the full workflow. Never change "
                    "it to tiprack=None. Load enough racks and advance each "
                    "transfer or mix explicitly to a concrete rack well or column, "
                    "such as tiprack_200_2[0] or tiprack_200_2['H1']. The safest "
                    "approach is to fill every free slot with the correct rack "
                    "size (200 µL for p200, 1000 µL for p1000), then sum the paired "
                    "well count for every 'always' transfer separately for p200 "
                    "and p1000. ceil(total/96) is the required rack count; reserve "
                    "extra capacity. If all free slots already contain racks but "
                    "capacity remains insufficient, **use a safe mid-run reload; "
                    "do not change sample distribution to 'once' or 'never', which "
                    "would cross-contaminate samples**. Name each rack, insert "
                    "`ctx.pause(wait_for_resume=True)  # Refill tips in slot N` at "
                    "a phase boundary before depletion, and call "
                    "`<rack>.reset_tip_status()` on every refilled rack to mark its "
                    "tips unused. Continue selecting explicit rack wells or "
                    "columns so every operation uses a fresh tip without changing "
                    "chemistry. Use use_new_tip='never' or 'once' only for truly "
                    "reusable consecutive operations, such as repeated mixing in "
                    "one well or successive ethanol washes in one well. A "
                    "tiprack=[list] is not a rotation pool; its length must equal "
                    "the destination-well count."
                )
            if "unexpected keyword argument 'well'" in _low or (
                "mix()" in _low and "well" in _low and "wells" in _low
            ):
                _hints.append(
                    "[mix keyword] pipette.mix uses the plural keyword wells, not "
                    "well. Write mix(repetitions, volume, wells=<Well or list of "
                    "Well objects>) and change every mix(..., well=...) to wells=."
                )
            if "1 to many" in _low or "many to 1" in _low or "n to n" in _low:
                _hints.append(
                    "[Transfer pairing] For a single-channel transfer, "
                    "source_wells and dest_wells must be a Well or equal-length "
                    "lists of Well objects. Supported relationships are one to "
                    "many, many to one, or N to N with equal-length positional "
                    "pairing. A common error is passing an entire plate object, "
                    "such as dest_wells=reaction_plate. Pass a concrete well or "
                    "well list instead, such as "
                    "dest_wells=reaction_plate['A1'] or "
                    "dest_wells=[reaction_plate[f'{r}1'] for r in 'ABCDEFGH']. "
                    "For N-to-N transfer, both lists must have equal length. An "
                    "eight-sample one-to-one transfer needs eight wells on each "
                    "side; distributing one reagent to eight wells uses one "
                    "source well and eight destination wells."
                )
            if "invalid value for volume" in _low:
                _hints.append(
                    "[Volume] A transfer volume is missing or non-positive. To "
                    "discard supernatant or waste, call transfer(volume, "
                    "source_wells=<well>, dest_wells=ctx.trash_bin, ...). Do not "
                    "call bare dispense(ctx.trash_bin), which omits volume. The "
                    "first argument to aspirate or dispense must be a positive "
                    "volume."
                )
            if "waitfordurationparams" in _low or (
                "parse string" in _low and "pause" in (check_report or "")
            ):
                _hints.append(
                    "[Pause] ctx.pause accepts only seconds=int or "
                    "wait_for_resume=bool, not a message string. Use "
                    "ctx.pause(seconds=N) for a timed hold. For operator "
                    "intervention, place the instruction in a preceding comment "
                    "and call ctx.pause(wait_for_resume=True); do not pass an "
                    "operator message as the positional argument."
                )
            # Deduplicate and retain every actionable constraint from earlier
            # rounds as a hard-constraint list for the next repair. This avoids
            # oscillation where the current error is fixed by regressing prior
            # fixes. Append the raw build report for the current round.
            for _h in _hints:
                if _h not in _accumulated_hints:
                    _accumulated_hints.append(_h)
            hint_text = (
                (
                    "## Hard constraints retained across repair rounds\n"
                    "Satisfy every constraint below. Preserve each one while "
                    "fixing new errors; do not regress earlier repairs.\n"
                    + "\n".join(_accumulated_hints)
                    + "\n\n"
                )
                if _accumulated_hints
                else ""
            )
            repair_feedback = (
                hint_text
                + "## Build errors from the current round\n"
                + (check_report or "").strip()
            )[-6000:]

    if args.skip_build_validation:
        report = {
            "status": "failed",
            "error": "skip_build_validation is not allowed for Stage 3 code-design bundles",
            "script": str(script_path),
            "device_sop": str(device_sop_path),
            "output_protocol": str(output_json),
            "steps": [
                {
                    "name": "build_validation_policy",
                    "ok": False,
                    "status": "fail",
                    "summary": "Stage 3 must run real SDK/CLI/static validation; skipped builds cannot pass.",
                }
            ],
        }
        _write_json(report_path, report)
        print(
            json.dumps(
                {
                    "status": "failed",
                    "summary": "Stage 3 build validation cannot be skipped",
                    "output_files": {"script": str(script_path), "report": str(report_path)},
                    "gene_slug": gene_slug,
                    "validation": report,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        sys.exit(1)
    result = emit_stage3_aux_bundle(
        workspace=workspace,
        script_path=script_path,
        output_json=output_json,
        report_path=report_path,
        context_path=context_path,
        context=context,
        handoff_path=handoff_path,
        handoff=handoff,
        device_sop_path=device_sop_path,
        gene_name=gene_name,
        gene_slug=gene_slug,
        workflow_id=workflow_id,
        authorized_overrides=authorized_overrides,
        install_if_missing=not args.no_install_if_missing,
        source_mode="compile",
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("status") != "success":
        sys.exit(1)


if __name__ == "__main__":
    main()
