"""
Auth related response schemas.
"""

from typing import Optional
from uuid import UUID

from pydantic import BaseModel


class UserResponse(BaseModel):
    """Serialized user profile returned by authentication endpoints."""

    id: UUID
    email: Optional[str] = None
    nickname: Optional[str] = None
    avatar: Optional[str] = None
    role: str
