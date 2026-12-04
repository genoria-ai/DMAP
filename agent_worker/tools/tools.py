"""Central tool registry shared by planner and executor nodes.

The worker distinguishes two tool categories:

- Stateless tools make external calls without depending on session sandbox state.
- Stateful tools depend on session files, shell access, or skill content and run
  through dedicated node handlers.
"""

from langchain_core.tools.base import BaseTool

from agent_worker.tools.search import web_search
from agent_worker.tools.e2b_tools import run_code, run_command
from agent_worker.tools.bio_tools import (
    hla_sequence,
    hla_sequence_ebi,
    swiss_model_project_submit,
    swiss_model_project_status,
    wait_and_download,
    cif_explor_all,
    hdock_pipline,
    predict_binding_affinity,
    search_pdb_structures,
)
from agent_worker.tools.sync_files import (
    download_file_from_server_to_sandbox,
    upload_file_from_sandbox_to_server,
)
from agent_worker.tools.skill_tools import read_skill_file
from agent_worker.tools.document_parse_tools import (
    read_document_parse_file,
    request_document_parse,
)
from agent_worker.tools.workspace_tools import inspect_workspace_file
from agent_worker.tools.input_inventory_tools import inspect_uploaded_inputs, read_uploaded_input_facts
from agent_worker.tools.expert_review import request_expert_review
from agent_worker.tools.dna_assembly_tools import (
    deliver_to_alphatool_device,
)
from agent_worker.tools.artifact_workspace import propose_artifact_revision

stateless_tools = [
    web_search,
    hla_sequence,
    hla_sequence_ebi,
    swiss_model_project_submit,
    swiss_model_project_status,
    wait_and_download,
    cif_explor_all,
    hdock_pipline,
    predict_binding_affinity,
    search_pdb_structures,
    propose_artifact_revision,
    request_expert_review,
]
stateless_tools_by_name: dict[str, BaseTool] = {t.name: t for t in stateless_tools}

# Some routing decisions only need to know whether a tool depends on the session
# sandbox, so keep a separate set of names without requiring callable objects.
stateful_tool_names = [
    "run_code",
    "run_command",
    "download_file_from_server_to_sandbox",
    "upload_file_from_sandbox_to_server",
    "read_skill_file",
    "request_document_parse",
    "read_document_parse_file",
    "inspect_uploaded_inputs",
    "read_uploaded_input_facts",
    "inspect_workspace_file",
    "deliver_to_alphatool_device",
]

# Expose stateful tool definitions so prompts and tool selection see the complete
# inventory; the worker intercepts and rewrites the actual execution path.
stateful_tools = [
    run_code,
    run_command,
    download_file_from_server_to_sandbox,
    upload_file_from_sandbox_to_server,
    read_skill_file,
    request_document_parse,
    read_document_parse_file,
    inspect_uploaded_inputs,
    read_uploaded_input_facts,
    inspect_workspace_file,
    deliver_to_alphatool_device,
]

# Stateful-tool schema registry: before dispatch, the execution path uses
# args_schema to validate or correct LLM-provided tool_input (C3 validation layer).
stateful_tools_by_name: dict[str, BaseTool] = {t.name: t for t in stateful_tools}

contextual_tool_names: set[str] = set()
contextual_tools: list = []

all_tools = stateless_tools + stateful_tools + contextual_tools
