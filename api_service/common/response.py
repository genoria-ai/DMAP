from typing import Generic, TypeVar, Optional, List
from pydantic import BaseModel

T = TypeVar("T")

class Response(BaseModel, Generic[T]):
    """Standard API response envelope."""
    code: int = 0
    msg: str = "success"
    data: Optional[T] = None

class Page(BaseModel, Generic[T]):
    """Page-number-based pagination response."""
    list: List[T]
    total: int
    pageIndex: int
    pageSize: int

class CursorPage(BaseModel, Generic[T]):
    """Cursor-based pagination response."""
    list: List[T]
    has_more: bool
    next_cursor: Optional[str] = None

def success(data=None, msg="success"):
    """Build a successful API response."""
    return Response(code=0, msg=msg, data=data)
