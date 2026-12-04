"""Receipt-bound continuation of an unsupported private-vector profile.

The profile probe is retained as evidence. Only its own validated human input
can authorize one explicit proposer attempt; generic failures remain terminal.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import shlex
from typing import Any

RESPONSE_KEY = "_private_vector_configuration_response"
PROPOSER = "/home/user/skills/vector-assembly-design/scripts/propose_vector_junction.py"


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _probe(run: dict[str, Any]) -> dict[str, Any] | None:
    from agent_worker.nodes import tools
    if not isinstance(run, dict) or run.get("name") != "run_command" or run.get("status") not in {"done", "error"}:
        return None
    if not isinstance(run.get("input"), dict):
        return None
    if tools._canonical_vector_junction_proposer_tokens(run.get("input")) is None:
        return None
    payload = tools._find_status_payload(run.get("output")) or {}
    binding = payload.get("input_contract") or {}
    if not isinstance(binding, dict):
        return None
    if (payload.get("status") != "requires_input"
        or payload.get("resolution_state") != "unsupported_vector_profile"
        or payload.get("missing_inputs") != ["private_vector_configuration"]
        or binding.get("owner_skill") != "vector-assembly-design"
        or binding.get("interaction_id") != "private_vector_configuration"):
        return None
    if isinstance(run.get("output"), dict) and run["output"].get("exit_code") not in (None, 0):
        return None
    return payload


def record_private_vector_response(step: dict, todo: dict, review: dict, response: Any) -> None:
    """Called only after the real interrupt response passed the input gate."""
    from agent_worker.nodes import tools
    binding = (review.get("data") or {}).get("interaction_contract") or {}
    if binding.get("interaction_id") != "private_vector_configuration":
        return
    if not tools._is_canonical_vector_input_boundary(review, todo) or tools._vector_input_resume_error(review, response):
        raise ValueError("private_vector_configuration_response_invalid")
    probes = [run for run in step.get("tool_runs") or [] if _probe(run) is not None]
    if len(probes) != 1 or _probe(probes[0])["input_contract"] != binding:
        raise ValueError("private_vector_configuration_probe_missing_or_ambiguous")
    parsed = tools._parse_structured_value(response) if isinstance(response, str) else response
    option = next(option for option in review["options"] if option["id"] == parsed["id"])
    values = tools._canonical_vector_scientific_values(parsed["params"], option)
    step[RESPONSE_KEY] = {
        "schema_version": "private_vector_configuration_response.v1",
        "todo_id": todo["id"], "source_tool_run_id": probes[0]["id"],
        "source_output_sha256": _digest(probes[0]["output"]),
        "review": copy.deepcopy(review), "response": copy.deepcopy(parsed),
        "scientific_values": values,
    }


def acknowledged_private_probe(state: Any, todo: dict, run: dict) -> bool:
    from agent_worker.nodes import tools
    payload = _probe(run)
    if payload is None or not tools._todo_uses_explicit_exact_vector_artifact(todo):
        return False
    records = [step.get(RESPONSE_KEY) for step in state.get("steps") or []
               if step.get("todo_id") == todo.get("id")
               and isinstance(step.get(RESPONSE_KEY), dict)
               and step[RESPONSE_KEY].get("source_tool_run_id") == run.get("id")]
    if len(records) != 1:
        return False
    record = records[0]
    review, response = record.get("review") or {}, record.get("response") or {}
    if not isinstance(review, dict) or not isinstance(response, dict):
        return False
    if (record.get("schema_version") != "private_vector_configuration_response.v1"
        or record.get("todo_id") != todo.get("id")
        or record.get("source_output_sha256") != _digest(run.get("output"))
        or (review.get("data") or {}).get("interaction_contract") != payload.get("input_contract")
        or not tools._is_canonical_vector_input_boundary(review, todo)
        or tools._vector_input_resume_error(review, response)):
        return False
    options = [option for option in review.get("options") or [] if option.get("id") == response.get("id")]
    if len(options) != 1:
        return False
    values = tools._canonical_vector_scientific_values(response["params"], options[0])
    configuration, error = tools._todo_reviewed_vector_configuration(todo)
    context = todo.get("context") or {}
    mirrors = [source["reviewed_vector_configuration"] for source in (todo,context)
               if "reviewed_vector_configuration" in source]
    return (error is None and bool(mirrors)
            and all(_digest(value) == _digest(values) for value in mirrors)
            and _digest(dict(configuration or {})) == _digest(values) == _digest(record.get("scientific_values")))


def private_proposer_retry_allowed(state: Any, todo: dict, entrypoint: str) -> bool:
    from agent_worker.nodes import tools
    if entrypoint != PROPOSER:
        return False
    runs = [run for step in state.get("steps") or [] if step.get("todo_id") == todo.get("id")
            for run in step.get("tool_runs") or [] if run.get("name") == "run_command"
            and run.get("status") in {"done", "error"}
            and tools._canonical_vector_junction_proposer_tokens(run.get("input")) is not None]
    return len(runs) == 1 and acknowledged_private_probe(state, todo, runs[0])


def explicit_proposer_invocation(state: Any, todo: dict, entrypoint: str) -> dict | None:
    from agent_worker.nodes import tools
    from agent_worker.vector_request_context import vector_phase_use_case
    if not private_proposer_retry_allowed(state, todo, entrypoint):
        return None
    configuration, error = tools._todo_reviewed_vector_configuration(todo)
    if error or not configuration:
        return None
    context = todo.get("context") or {}
    slug = tools._canonical_todo_scalar(todo, "sequence_output_slug")
    if any(source.get("sequence_output_slug") for source in (todo, context)) and not slug:
        return None
    slug = slug or tools._canonical_filename_slug(tools._canonical_todo_scalar(todo, "requested_target") or "target")
    if not re.fullmatch(r"[a-z0-9]+(?:[_-][a-z0-9]+)*", slug):
        return None
    root = "/home/user/bucket/" + slug
    host = tools._canonical_todo_scalar(todo, "confirmed_expression_host") or tools._canonical_todo_scalar(todo, "expression_host")
    use_case = vector_phase_use_case(todo)
    if not host or not use_case:
        return None
    tokens = ["python3", PROPOSER, "--resolved-vector", root + "_resolved_vector.json",
              "--junction-mode", configuration["junction_mode"], "--expression-host", host, "--use-case", use_case]
    if configuration["junction_mode"] == "restriction_sites":
        fields = {"--site-5":"site_5", "--site-3":"site_3"}
        for flag, key in (("--site-5-position","site_5_position"),("--site-3-position","site_3_position")):
            if configuration.get(key) is not None:
                fields[flag] = key
    elif configuration["junction_mode"] == "coordinates":
        fields = {"--junction-start":"junction_start", "--junction-end":"junction_end"}
    else:
        return None
    for flag, key in fields.items():
        if configuration.get(key) in (None, ""):
            return None
        tokens.extend([flag, str(configuration[key])])
    for key, positive, negative in (
        ("n_terminal_tag","--n-terminal-tag","--no-n-terminal-tag"),
        ("c_terminal_tag","--c-terminal-tag","--no-c-terminal-tag"),
        ("expect_insert_start","--expect-insert-start","--no-expect-insert-start"),
        ("expect_insert_stop","--expect-insert-stop","--no-expect-insert-stop"),
    ):
        if type(configuration.get(key)) is not bool:
            return None
        tokens.append(positive if configuration[key] else negative)
    for flag, key in (("--bases-before-insert","bases_before_insert"),
                      ("--selection-marker","selection_marker"),("--plate-antibiotic","plate_antibiotic"),
                      ("--plate-antibiotic-concentration-ug-ml","plate_antibiotic_concentration_ug_ml"),
                      ("--selection-confirmation-basis","selection_confirmation_basis"),
                      ("--selection-evidence-reference","selection_evidence_reference")):
        if configuration.get(key) in (None, ""):
            return None
        tokens.extend([flag, str(configuration[key])])
    proposal = {"path": root + "_vector_junction_proposal.json"}
    decision = {"path": root + "_vector_junction_decision.json"}
    tokens.extend(["--output-decision", decision["path"], "--output", proposal["path"]])
    if tools._explicit_vector_junction_producer_argument_error(tokens,todo=todo,
        proposal_artifact=proposal,decision_artifact=decision,resolved_artifact={"path":root+"_resolved_vector.json"}):
        return None
    return {"command": shlex.join(tokens)}
