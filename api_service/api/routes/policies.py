"""Read-only routes exposing runtime policy documents such as biosafety.

The UI links blocked-action cards to /api/policies/biosafety, and auditors can
retrieve the same evidence directly. The text comes from
agent_worker/biosafety_policy.md and is loaded by
agent_worker.prompts.biosafety_policy_text(), which validates at startup that
the file exists and is not empty.
"""

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from loguru import logger

from agent_worker.prompts import biosafety_policy_text

router = APIRouter(prefix="/policies", tags=["policies"])


@router.get(
    "/biosafety",
    response_class=PlainTextResponse,
    responses={
        200: {"content": {"text/markdown": {}}},
        503: {"description": "biosafety policy unavailable"},
    },
)
async def get_biosafety_policy() -> PlainTextResponse:
    """Return the complete Markdown for the active biosafety policy."""
    try:
        text = biosafety_policy_text()
    except FileNotFoundError as exc:
        logger.error(f"[policies/biosafety] policy file missing: {exc}")
        raise HTTPException(status_code=503, detail="biosafety policy unavailable")
    except RuntimeError as exc:
        logger.error(f"[policies/biosafety] policy file invalid: {exc}")
        raise HTTPException(status_code=503, detail="biosafety policy unavailable")
    return PlainTextResponse(content=text, media_type="text/markdown; charset=utf-8")
