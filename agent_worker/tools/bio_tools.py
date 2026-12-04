"""Domain tools that proxy external bioinformatics services.

Most functions call an internal remote tool host or a public scientific API.
They are stateless from the worker's perspective, but still carry network
latency, upstream timeout, and third-party failure semantics.
"""

import requests
from requests import Response
import os
import json
from loguru import logger

from langchain_core.tools import tool
from dotenv import load_dotenv

load_dotenv()

REMOTE_TOOL_HOST = os.getenv("REMOTE_TOOL_HOST")
SWISS_MODEL_TOKEN = os.getenv("SWISS_MODEL_TOKEN")
logger.info(f"REMOTE_TOOL_HOST: {REMOTE_TOOL_HOST}")
headers = {"x-api-key": "datax123456"}


@tool
def hla_sequence(allele_name: str) -> str:
    """Fetch one HLA allele protein sequence from the remote tool host.

    Args:
        allele_name: Full allele identifier, for example `A*02:01:01:01`.

    Returns:
        Protein sequence returned by the upstream service.
    """
    logger.info(f"[hla_sequence]: Fetching HLA sequence for allele: {allele_name}")
    if not REMOTE_TOOL_HOST:
        raise RuntimeError("REMOTE_TOOL_HOST is not configured.")

    resp: Response = requests.post(
        url=f"{REMOTE_TOOL_HOST.rstrip('/')}/api/hla-sequence",
        headers=headers,
        json={
            "allele_name": allele_name,
            "seq_type": "protein",
            "match": "eq",
            "timeout": 60,
            "use_env_proxy": False,
        },
        timeout=60,
    )
    logger.debug(f"Request parameters: allele_name={allele_name}")
    resp.raise_for_status()

    payload = resp.json()
    logger.info(f"Response payload: {payload}")
    sequence: str = payload.get("sequence")
    if not sequence:
        raise ValueError("Sequence not found in response.")

    return sequence


@tool
def hla_sequence_ebi(allele_name: str) -> str:
    """Fetch an HLA protein sequence directly from the EBI IPD-IMGT/HLA API.

    Args:
        allele_name: Full HLA allele identifier.

    Returns:
        Protein sequence parsed from the FASTA-style response.

    Raises:
        RuntimeError: The upstream HTTP request failed.
        ValueError: The allele was not found or the response was malformed.
    """
    allele_name = allele_name.strip()
    logger.info(f"[hla_sequence_ebi]: Fetching HLA sequence for allele: {allele_name}")

    url = "https://www.ebi.ac.uk/cgi-bin/ipd/api/allele/download"
    params = {"query": f'eq(name,"{allele_name}")', "type": "protein"}

    try:
        resp: Response = requests.get(url, params=params, timeout=30)
        resp.raise_for_status()
    except requests.exceptions.RequestException as e:
        logger.error(f"[hla_sequence_ebi]: HTTP request failed for {allele_name}: {e}")
        raise RuntimeError(f"Failed to communicate with EBI API: {e}")

    content = resp.text.strip()
    if not content:
        raise ValueError(
            f"No sequence found for allele: {allele_name}. Please ensure the name is accurate (e.g., 'A*01:01:01:01')."
        )

    # EBI returns FASTA-style text rather than JSON.
    lines = content.splitlines()
    if not lines or not lines[0].startswith(">"):
        logger.error(
            f"[hla_sequence_ebi]: Unexpected response format for {allele_name}"
        )
        raise ValueError(
            f"Unexpected response format from EBI for allele: {allele_name}"
        )

    sequence = "".join(lines[1:]).strip()

    if not sequence:
        raise ValueError(f"Sequence body is empty for allele: {allele_name}")

    logger.info(
        f"[hla_sequence_ebi]: Successfully fetched {allele_name} sequence (length: {len(sequence)})"
    )
    return sequence


@tool
def swiss_model_project_submit(target_sequences: str, project_title: str) -> str:
    """Submit a SWISS-MODEL project through the remote tool host.

    Args:
        target_sequences: Input sequences forwarded to the modeling service.
        project_title: Human-readable project title.

    Returns:
        Remote SWISS-MODEL project identifier.
    """
    logger.info(
        f"[swiss_model_project_submit]: Submitting task for project: {project_title}"
    )
    if not SWISS_MODEL_TOKEN:
        raise RuntimeError("SWISS_MODEL_TOKEN is not configured.")

    resp: Response = requests.post(
        url=f"{REMOTE_TOOL_HOST.rstrip('/')}/api/swiss/submit",
        headers=headers,
        json={
            "target_sequences": target_sequences,
            "project_title": project_title,
            "token": SWISS_MODEL_TOKEN,
            "timeout": 60,
        },
        timeout=30,
    )
    resp.raise_for_status()

    payload = resp.json()
    logger.info(f"Response payload: {payload}")
    project_id: str = payload.get("project_id")
    if not project_id:
        raise ValueError("Project ID not found in response.")

    return project_id


@tool
def swiss_model_project_status(project_id: str) -> str:
    """Query the current status of a SWISS-MODEL project.

    Args:
        project_id: Remote project identifier returned at submission.

    Returns:
        Status string such as `RUNNING`, `COMPLETED`, or `FAILED`.
    """
    logger.info(
        f"[swiss_model_project_status]: Checking status for project ID: {project_id}"
    )
    if not SWISS_MODEL_TOKEN:
        raise RuntimeError("SWISS_MODEL_TOKEN is not configured.")

    resp: Response = requests.get(
        url=f"{REMOTE_TOOL_HOST.rstrip('/')}/api/swiss/{project_id}/status?token={SWISS_MODEL_TOKEN}&timeout=5",
        headers=headers,
        timeout=10,
    )
    resp.raise_for_status()

    payload = resp.json()
    logger.info(f"Response payload: {payload}")
    status: str = payload.get("status")
    if not status:
        raise ValueError("Status not found in response.")

    return status


@tool
def wait_and_download(project_id: str, dest_dir: str) -> list[str]:
    """Wait for SWISS-MODEL to finish and download results on the tool host.

    Args:
        project_id: SWISS-MODEL project identifier.
        dest_dir: Absolute destination directory on the remote tool host.

    Returns:
        Paths to downloaded model artifacts on the remote host. The agent
        normally follows with a sandbox download step to bring them into the
        workspace.
    """
    logger.info(
        f"[wait_and_download]: Downloading results for project ID: {project_id} to {dest_dir}"
    )
    if not REMOTE_TOOL_HOST:
        raise RuntimeError("REMOTE_TOOL_HOST is not configured.")

    resp: Response = requests.post(
        url=f"{REMOTE_TOOL_HOST.rstrip('/')}/api/swiss/{project_id}/wait-and-download",
        headers=headers,
        json={
            "dest_dir": dest_dir,
            "token": SWISS_MODEL_TOKEN,
            "poll_every": 60,
            "max_wait": 3600,
            "timeout_per_request": 60,
            "formats": ["pdb", "cif"],
        },
        timeout=60,
    )
    resp.raise_for_status()

    payload = resp.json()
    logger.info(f"Response payload: {payload}")
    models_saved: list[str] = payload.get("models_saved")
    if not models_saved:
        raise ValueError("Models saved not found in response.")

    return models_saved


@tool
def cif_explor_all() -> dict:
    """Extract predefined structural components from the fixed 7T0L template.

    This tool is deprecated and retained only for legacy workflow compatibility.
    New template-extraction flows should use `scripts/extract_antibody.py` with
    dynamically downloaded templates.

    Returns:
        Mapping from logical structure names to paths on the remote tool host.
    """
    logger.info("[cif_explor_all]: Extracting components from 7T0L")
    if not REMOTE_TOOL_HOST:
        raise RuntimeError("REMOTE_TOOL_HOST is not configured.")

    resp: Response = requests.post(
        url=f"{REMOTE_TOOL_HOST.rstrip('/')}/api/cif/export-all",
        headers=headers,
        json={
            "input_dir": os.getenv("HDOCK_INPUT_DIR", ""),
            "structure_id": "7T0L",
            "out_dir": "/tmp/export_all/",
            "altloc_policy": "A",
            "keep_hetatm": False,
            "keep_water": False,
            "quiet_parser": True,
        },
        timeout=60,
    )
    resp.raise_for_status()

    payload = resp.json()
    logger.info(f"Response payload: {payload}")

    pdb_paths = payload.get("pdb_paths")
    if not pdb_paths:
        raise ValueError("pdb_paths not found in response.")

    return pdb_paths


@tool
def hdock_pipline(
    antigen_file: str,
    fab_file: str,
    output_dir: str,
    hdock_dir: str = os.getenv("HDOCK_DIR", ""),
) -> dict:
    """Run the HDOCK docking pipeline on the remote tool host.

    Args:
        antigen_file: Path to the remote antigen structure file.
        fab_file: Path to the remote Fab structure file.
        output_dir: Remote directory for docking results.
        hdock_dir: HDOCK runtime installation directory.

    Returns:
        Parsed JSON result returned by the remote docking service.
    """
    logger.info("hdock pipline")
    if not REMOTE_TOOL_HOST:
        raise RuntimeError("REMOTE_TOOL_HOST is not configured.")

    resp: Response = requests.post(
        url=f"{REMOTE_TOOL_HOST.rstrip('/')}/api/hdock/pipeline",
        headers=headers,
        json={
            "antigen_file": antigen_file,
            "fab_file": fab_file,
            "output_dir": output_dir,
            "hdock_dir": hdock_dir,
            # "hdock_archive": hdock_archive,
            "nmax": 1,
        },
        timeout=1200,  # 20 minutes
    )
    resp.raise_for_status()
    payload = resp.json()
    logger.info(f"Response payload: {payload}")

    return payload


@tool
def predict_binding_affinity(
    model_pdb: str,
    antigen_pdb: str,
    fab_pdb: str,
    template_pdb: str,
    output_dir: str = os.getenv("HDOCK_OUTPUT_DIR", ""),
):
    """Predict binding affinity for a docked antigen-Fab model.

    Args:
        model_pdb: Remote path to the docked model PDB.
        antigen_pdb: Remote path to the antigen PDB.
        fab_pdb: Remote path to the Fab PDB.
        template_pdb: Remote path to the template PDB.
        output_dir: Remote output directory for the result report.

    Returns:
        Affinity-analysis JSON returned by the remote service.
    """
    logger.info("predict binding affinity")
    if not REMOTE_TOOL_HOST:
        raise RuntimeError("REMOTE_TOOL_HOST is not configured.")

    resp: Response = requests.post(
        url=f"{REMOTE_TOOL_HOST.rstrip('/')}/api/affinity/full",
        headers=headers,
        json={
            "model_pdb": model_pdb,
            "antigen_pdb": antigen_pdb,
            "fab_pdb": fab_pdb,
            "template_pdb": template_pdb,
            # "prodigy_exe": "string",
            "output_dir": output_dir,
        },
        timeout=300,
    )
    resp.raise_for_status()
    payload = resp.json()
    logger.info(f"Response payload: {payload}")

    return payload


@tool
def search_pdb_structures(query: str, max_results: int = 5) -> dict:
    """Search the RCSB PDB catalog for candidate structure templates.

    Args:
        query: Full-text query, for example `HLA-B` or `MHC class I antibody`.
        max_results: Maximum number of results to return.

    Returns:
        Dictionary containing a success flag, total result count, PDB ID list,
        and the raw RCSB result set for downstream selection.
    """
    logger.info(f"[search_pdb_structures]: Searching PDB for: {query}")

    search_url = "https://search.rcsb.org/rcsbsearch/v2/query"

    query_json = {
        "query": {
            "type": "terminal",
            "service": "full_text",
            "parameters": {"value": query},
        },
        "return_type": "entry",
        "request_options": {
            "paginate": {"start": 0, "rows": max_results},
            "results_content_type": ["experimental"],
        },
    }

    try:
        resp = requests.post(
            search_url,
            headers={"Content-Type": "application/json"},
            data=json.dumps(query_json),
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()

        result_set = data.get("result_set", [])
        pdb_ids = [
            item.get("identifier") for item in result_set if item.get("identifier")
        ]
        total_count = data.get("total_count", 0)

        logger.info(
            f"[search_pdb_structures]: Found {total_count} total, returning {len(pdb_ids)} PDB IDs"
        )

        return {
            "success": True,
            "total_count": total_count,
            "pdb_ids": pdb_ids,
            "results": result_set,
        }

    except requests.exceptions.RequestException as e:
        logger.error(f"[search_pdb_structures]: Request failed: {e}")
        return {
            "success": False,
            "error": f"PDB search failed: {str(e)}",
            "pdb_ids": [],
            "results": [],
        }
