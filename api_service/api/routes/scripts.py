"""Manual fallback routes for executing predefined server-side scripts.

These endpoints predate the complete agent workflow and remain available for
operations and manual troubleshooting. They expose only a fixed script
directory and intentionally retain narrow execution semantics.
"""

import json
import os
import subprocess
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from loguru import logger

from api_service.api.deps import get_current_user
from contracts.events import sanitize_public_runtime_identity_data
from models.user import User

router = APIRouter(prefix="/scripts", tags=["scripts"])

# Predefined script directory; only files inside it may be executed.
SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "data" / "scripts"


class RunScriptRequest(BaseModel):
    """Request body for starting one predefined script."""

    script_name: str
    params: dict = {}


class RunScriptResponse(BaseModel):
    """Execution result returned after the subprocess exits or times out."""

    success: bool
    script_name: str
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0


@router.get("/list")
async def list_scripts(_current_user: User = Depends(get_current_user)):
    """List visible predefined scripts and their basic metadata."""
    if not SCRIPTS_DIR.exists():
        return {"scripts": []}

    scripts = [
        {
            "name": f.name,
            "size": f.stat().st_size,
            "type": f.suffix,
        }
        for f in sorted(SCRIPTS_DIR.iterdir())
        if f.is_file() and not f.name.startswith(".")
    ]
    return {"scripts": scripts}


@router.post("/run", response_model=RunScriptResponse)
async def run_script(
    request: RunScriptRequest,
    _current_user: User = Depends(get_current_user),
):
    """Execute one predefined script in a restricted subprocess.

    The script receives JSON-encoded parameters through `SCRIPT_PARAMS`. This
    endpoint does not permit arbitrary shell execution; it resolves only files
    in `SCRIPTS_DIR` and applies a fixed timeout.
    """
    script_path = SCRIPTS_DIR / request.script_name

    # Reject path traversal outside the predefined script directory.
    script_path = script_path.resolve()
    if not script_path.is_relative_to(SCRIPTS_DIR.resolve()):
        raise HTTPException(status_code=400, detail="Invalid script path")

    if not script_path.exists():
        raise HTTPException(
            status_code=404,
            detail=f"Script not found: {request.script_name}"
        )

    logger.info(f"Executing script: {request.script_name}")

    try:
        env = {**os.environ, "SCRIPT_PARAMS": json.dumps(request.params)}
        result = subprocess.run(
            ["python3", str(script_path)],
            capture_output=True,
            text=True,
            timeout=300,
            cwd=str(SCRIPTS_DIR),
            env=env,
        )

        return RunScriptResponse(
            success=result.returncode == 0,
            script_name=request.script_name,
            stdout=str(sanitize_public_runtime_identity_data(result.stdout)),
            stderr=str(sanitize_public_runtime_identity_data(result.stderr)),
            exit_code=result.returncode,
        )

    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=408, detail="Script execution timed out (300s)")
    except Exception as e:
        logger.error(f"Script execution failed: {e}")
        raise HTTPException(status_code=500, detail="Script execution failed") from e
