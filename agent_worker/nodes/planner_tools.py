"""Low-side-effect research tool node for the planner."""

import asyncio
import json
from typing import List, Dict, Any, cast

from loguru import logger
from langchain_core.tools import BaseTool
from langchain_core.messages import BaseMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.prebuilt import ToolNode

from contracts.state import AgentState, Step, SearchLink
from agent_worker.tools.search import web_search
from agent_worker.workspace_artifacts import (
    classify_artifact,
    inspect_workspace_file_evidence,
    normalize_workspace_relative_path,
)
from infra.artifact_repo import list_session_objects, strip_session_prefix
from agent_worker.sandbox.sandbox_manager import sandbox_manager
from agent_worker.skill_manager import skill_manager
from agent_worker.guards.cancel import raise_if_run_cancelled
from agent_worker.sandbox.aio_sandbox_manager import SandboxUnavailableError
from agent_worker.read_skill_file_contract import canonicalize_read_skill_input
from agent_worker.document_request_guard import document_guard_required
CommandExitException = RuntimeError


# Stateless planner tools can execute directly through `ToolNode`.
planner_stateless_tools: List[BaseTool] = [
    web_search,
]
planner_tool_node = ToolNode(planner_stateless_tools)

# Stateful planner tools still require the session sandbox because they read
# skill files or depend on workspace resources.
planner_stateful_tool_names = {
    "read_skill_file",
    "list_workspace_files",
    "inspect_workspace_file",
}


def _planner_tool_observation_failed(observation: Any) -> bool:
    """Recognize stateful planner-tool failures before summarizing them."""

    if isinstance(observation, dict):
        return str(observation.get("status") or "").lower() in {
            "error",
            "failed",
            "blocked",
        }
    if not isinstance(observation, str):
        return False
    stripped = observation.strip()
    if stripped.lower().startswith("error:"):
        return True
    try:
        parsed = json.loads(stripped)
    except (TypeError, json.JSONDecodeError):
        return False
    return isinstance(parsed, dict) and str(parsed.get("status") or "").lower() in {
        "error",
        "failed",
        "blocked",
    }


def _canonicalize_read_skill_input(
    tool_input: Any,
) -> tuple[dict[str, Any], str | None]:
    """Normalize legacy planner checkpoint aliases without guessing ownership."""
    try:
        return canonicalize_read_skill_input(tool_input), None
    except ValueError as exc:
        return {}, str(exc)


async def planner_tools_node(state: AgentState, config: RunnableConfig) -> dict:
    """Execute a planner-stage tool and write its result back to state."""
    steps: List[Step] = state["steps"]
    await raise_if_run_cancelled(config)
    if not steps:
        return {}

    last_step = steps[-1]
    runs = last_step.get("tool_runs") or []

    current_run = None
    for r in reversed(runs):
        if r["status"] == "running":
            current_run = r
            break

    if current_run is None:
        logger.warning("[planner_tools_node] No running tool_run found, skipping")
        return {}

    tool_name = current_run.get("name")
    tool_input = current_run.get("input") or {}
    approved_skill_read = (tool_name == "read_skill_file" and isinstance(tool_input, dict)
                           and tool_input.get("skill_name") == "uploaded-input-inspection")
    if not approved_skill_read:
        if await document_guard_required(state, config, tool_name=tool_name, tool_input=tool_input):
            code = "document_comparison_requires_approved_inspection"
            observation = json.dumps({"status": "blocked", "error": code})
            current_run.update(status="done", error=code, output=observation)
            last_step.update(status="done", result_summary="The approved metadata inspection must supply the evidence.")
            message = ToolMessage(content=observation, tool_call_id=str(current_run.get("id") or tool_name))
            return {"steps": steps, "messages": [message]}

    if tool_name == "read_skill_file":
        tool_input, input_error = _canonicalize_read_skill_input(tool_input)
        if input_error:
            observation = f"Error: {input_error}"
            current_run["output"] = observation
            current_run["status"] = "done"
            current_run["error"] = "planner_tool_input_invalid"
            last_step["result_summary"] = (
                "Capability instructions could not be loaded."
            )
            last_step["status"] = "done"
            return {
                "messages": [
                    ToolMessage(
                        content=observation,
                        tool_call_id=str(current_run.get("id") or tool_name),
                    )
                ],
                "steps": steps,
            }
        current_run["input"] = tool_input

    logger.info(f"[planner_tools_node] Executing tool: {tool_name}")

    if tool_name in planner_stateful_tool_names:
        await raise_if_run_cancelled(config)
        observation = await _invoke_planner_stateful_tool(tool_name, tool_input, config)
        observation_failed = _planner_tool_observation_failed(observation)
        if observation_failed and tool_name == "read_skill_file":
            result_summary = "Capability instructions could not be loaded."
        elif observation_failed:
            result_summary = "The planning tool could not complete."
        elif tool_name == "read_skill_file":
            result_summary = f"Loaded capability instructions ({len(observation)} characters)."
        elif tool_name == "list_workspace_files":
            result_summary = "Listed workspace files."
        else:
            result_summary = "Read the workspace file evidence summary."
    elif tool_name == "web_search":
        await raise_if_run_cancelled(config)
        tool_update: Dict[str, Any] = planner_tool_node.invoke(state)
        new_messages: List[BaseMessage] = tool_update["messages"]
        tool_msg = new_messages[-1]
        raw = tool_msg.content

        tavily_data = _parse_tavily_payload(raw)
        logger.debug(f"Parsed Tavily data: {tavily_data}")
        observation = tavily_data or raw
        answer = tavily_data.get("answer") or ""
        results = tavily_data.get("results") or []

        links: List[SearchLink] = []
        for item in results:
            link: SearchLink = {
                "url": item.get("url"),
                "title": item.get("title"),
                "source": item.get("source"),
                "favicon": item.get("favicon"),
            }
            links.append(link)

        last_step["search_links"] = links
        result_summary = answer or "Completed the web search."

        current_run["output"] = observation
        current_run["status"] = "done"
        last_step["result_summary"] = result_summary
        last_step["status"] = "done"

        return {
            "messages": new_messages,
            "steps": steps,
        }
    else:
        observation = f"Error: Unknown planner tool '{tool_name}'"
        result_summary = observation

    current_run["output"] = observation
    current_run["status"] = "done"
    if tool_name in planner_stateful_tool_names and _planner_tool_observation_failed(
        observation
    ):
        current_run["error"] = "planner_tool_failed"
    last_step["result_summary"] = result_summary
    last_step["status"] = "done"

    tool_message = ToolMessage(
        content=str(observation),
        tool_call_id=str(current_run.get("id") or tool_name),
    )

    return {
        "messages": [tool_message],
        "steps": steps,
    }


async def _invoke_planner_stateful_tool(
    tool_name: str, tool_input: Dict[str, Any], config: RunnableConfig
) -> str:
    """Execute a planner tool through the session sandbox."""
    configurable = config.get("configurable", {})
    session_id = configurable.get("session_id") or configurable.get(
        "thread_id", "default"
    )
    user_id = configurable.get("user_id", "")

    logger.info(
        f"[_invoke_planner_stateful_tool] Invoking {tool_name} (session={session_id}, user={user_id})"
    )

    if tool_name == "list_workspace_files":
        return await asyncio.to_thread(_list_workspace_files, user_id, session_id)
    if tool_name == "inspect_workspace_file":
        return await asyncio.to_thread(
            _inspect_workspace_file,
            user_id,
            session_id,
            tool_input.get("path"),
            tool_input.get("max_bytes"),
        )
    if tool_name == "read_skill_file":
        return skill_manager.read_skill_file_content(
            tool_input.get("skill_name"),
            tool_input.get("file_name", "SKILL.md"),
        )

    manager = await sandbox_manager.get_or_create_manager(session_id, user_id)

    if not manager.is_running():
        logger.info(f"[planner] Sandbox lazy initializing for session {session_id}...")
        try:
            sandbox_id = await asyncio.to_thread(manager.ensure_sandbox)
        except SandboxUnavailableError as e:
            return f"Error: Sandbox unavailable — {e.reason}"
        if sandbox_id:
            await sandbox_manager.persist_sandbox_id(session_id, sandbox_id)

    return f"Error: Unknown stateful planner tool '{tool_name}'"


def _list_workspace_files(user_id: str, session_id: str) -> str:
    if not user_id or not session_id:
        return json.dumps(
            {"status": "error", "error": "missing user_id/session_id"},
            ensure_ascii=False,
        )

    try:
        objects = list_session_objects(user_id, session_id)
    except Exception as exc:
        return json.dumps(
            {
                "status": "error",
                "error": type(exc).__name__,
                "message": str(exc),
            },
            ensure_ascii=False,
        )

    files = []
    for storage_key, meta in sorted(objects.items()):
        relative_path = strip_session_prefix(storage_key, user_id, session_id)
        artifact = classify_artifact(relative_path) or {}
        files.append(
            {
                "path": relative_path,
                "file_name": relative_path.rsplit("/", 1)[-1],
                "size_bytes": meta.size_bytes,
                "content_type": meta.content_type,
                "artifact_type": artifact.get("type"),
                "source": artifact.get("source"),
                "trust": artifact.get("trust"),
            }
        )

    return json.dumps({"status": "ok", "files": files}, ensure_ascii=False, indent=2)


def _inspect_workspace_file(
    user_id: str,
    session_id: str,
    path: str | None,
    max_bytes: Any = None,
) -> str:
    normalized_path = normalize_workspace_relative_path(path)
    if not normalized_path:
        return json.dumps(
            {"status": "error", "error": "path is required"},
            ensure_ascii=False,
        )

    try:
        max_bytes_int = int(max_bytes or 1_000_000)
    except (TypeError, ValueError):
        max_bytes_int = 1_000_000

    evidence = inspect_workspace_file_evidence(
        user_id,
        session_id,
        normalized_path,
        max_bytes=max_bytes_int,
    )
    return json.dumps(evidence, ensure_ascii=False, indent=2)


async def _load_skill_file(manager, skill_name: str, filename: str) -> str:
    """Read a skill file from the sandbox-mounted skills directory."""
    if not skill_name:
        return "Error: skill_name is required"
    if not filename:
        filename = "SKILL.md"

    resolved_path = skill_manager.resolve_skill_path(skill_name) or skill_name
    file_path = f"/home/user/skills/{resolved_path}/{filename}"
    logger.info(f"[_load_skill_file] Reading: {file_path}")

    try:
        result = await asyncio.to_thread(manager.run_command, f"cat {file_path}")
    except CommandExitException as e:
        logger.warning(f"[_load_skill_file] Command failed: {e}")
        return f"Error: Skill '{skill_name}' or file '{filename}' not found. Please check the spelling."
    except Exception as e:
        logger.error(f"[_load_skill_file] Unexpected error: {e}")
        return f"Error reading {filename}: {str(e)}"

    if result.get("exit_code") != 0:
        stderr = result.get("stderr", "")
        if "No such file" in stderr:
            logger.warning(f"[_load_skill_file] File not found: {file_path}")
            return f"Error: Skill '{skill_name}' or file '{filename}' not found. Please check the skill name."
        logger.error(f"[_load_skill_file] Error reading: {stderr}")
        return f"Error reading {filename}: {stderr}"

    content = result.get("stdout", "")

    # Exclude skill frontmatter metadata when injecting content into a prompt.
    if filename == "SKILL.md" and content.startswith("---"):
        parts = content.split("---", 2)
        if len(parts) >= 3:
            content = parts[2].strip()

    logger.info(
        f"[_load_skill_file] Successfully loaded {filename} for {skill_name} ({len(content)} chars)"
    )
    return content


def _parse_tavily_payload(raw_content: Any) -> Dict[str, Any]:
    """Parse Tavily output into a normalized dictionary."""
    logger.debug(f"Raw Tavily tool output: {raw_content}")
    if isinstance(raw_content, str):
        try:
            return json.loads(raw_content)
        except Exception:
            import ast

            try:
                return cast(Dict[str, Any], ast.literal_eval(raw_content))
            except Exception:
                return {}

    if isinstance(raw_content, dict):
        return raw_content

    if (
        isinstance(raw_content, list)
        and raw_content
        and isinstance(raw_content[0], dict)
    ):
        return raw_content[0]

    return {}
