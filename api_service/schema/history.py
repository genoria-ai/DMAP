"""Schemas used by conversation-history replay endpoints."""

from typing import List, Optional, Any, Dict
from uuid import UUID
from pydantic import BaseModel, Field

class AgentHistoryReq(BaseModel):
    """Request body for loading mixed message and event history."""

    run_id: Optional[UUID] = Field(None, description="Run ID to fetch specific history")
    after_seq: Optional[int] = Field(None, description="Cursor for pagination")
    limit: int = Field(50, description="Max number of items to return")

class AgentHistoryResp(BaseModel):
    """Conversation-history replay response container."""

    items: List[Dict[str, Any]]
