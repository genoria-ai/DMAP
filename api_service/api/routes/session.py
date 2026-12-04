"""Session routes used by the browser sidebar and conversation header."""

from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from infra.database import get_db
from api_service.common import success, CursorPage, ResponseError
from api_service.schema.session import (
    SessionCreateReq,
    SessionActivityResp,
    SessionResp,
    SessionListItem,
    SessionTitleGenReq,
    SessionUpdateReq,
)
from api_service.service.run import RunService
from api_service.service.session import SessionService, public_session_title
from api_service.core.llm import get_openai_client
from api_service.api.deps import get_current_user
from models.user import User

router = APIRouter(prefix="/conversation", tags=["Session Conversation"])


def _parse_cursor(cursor: str | None) -> int:
    """Parse a sidebar pagination cursor into a nonnegative offset."""
    if cursor is None:
        return 0
    try:
        return max(int(cursor), 0)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc


@router.get("/list")
async def conversation_list(
    cursor: str | None = Query(None),
    limit: int = Query(20, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List conversations owned by the current user."""
    offset = _parse_cursor(cursor)

    sessions, has_more = await SessionService.list_by_cursor(
        db=db, user_id=current_user.id, offset=offset, limit=limit
    )
    activity_by_session = await RunService.list_session_activity_views(
        db,
        session_ids=[session.id for session in sessions],
        user_id=current_user.id,
    )
    items = []
    for session in sessions:
        activity = activity_by_session.get(session.id, {})
        items.append(
            SessionListItem(
                id=session.id,
                title=public_session_title(session),
                updated_at=session.updated_at,
                active_run_id=activity.get("active_run_id"),
                active_run_status=activity.get("active_run_status"),
                activity_state=activity.get("activity_state"),
                activity_label=activity.get("activity_label"),
                status_message=activity.get("status_message"),
                last_event_at=activity.get("last_event_at"),
                last_activity_at=activity.get("last_activity_at"),
                seconds_since_activity=activity.get("seconds_since_activity"),
                is_stalled=bool(activity.get("is_stalled")),
                stale_after_seconds=activity.get("stale_after_seconds"),
            )
        )
    next_cursor = str(offset + len(items)) if has_more else None
    return success(
        data=CursorPage(list=items, has_more=has_more, next_cursor=next_cursor)
    )


@router.post("/create")
async def create_conversation(
    payload: SessionCreateReq,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a conversation."""
    session = await SessionService.create(db, current_user.id, payload)
    response = SessionResp.from_orm(session)
    response.title = public_session_title(session)
    return success(data=response)


@router.post("/{c_id}/title_generate")
async def generate_title(
    c_id: UUID,
    payload: SessionTitleGenReq,
    db: AsyncSession = Depends(get_db),
    llm=Depends(get_openai_client),
    current_user: User = Depends(get_current_user),
):
    """Generate and persist a concise conversation title."""
    session = await SessionService.generate_title(
        db, current_user.id, c_id, payload.message, llm
    )
    if session is None:
        raise ResponseError()
    response = SessionResp.from_orm(session)
    response.title = public_session_title(session)
    return success(data=response)


@router.post("/{c_id}/title")
async def update_title(
    c_id: UUID,
    payload: SessionUpdateReq,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update the title of a conversation owned by the current user."""
    session = await SessionService.update_title(
        db, current_user.id, c_id, payload.title
    )
    if session is None:
        raise ResponseError(message="Session not found or permission denied")
    response = SessionResp.from_orm(session)
    response.title = public_session_title(session)
    return success(data=response)


@router.post("/{c_id}/delete")
async def delete_conversation(
    c_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Soft-delete a conversation owned by the current user."""
    success_deleted = await SessionService.delete_session(db, current_user.id, c_id)
    if not success_deleted:
        raise ResponseError(message="Session not found or permission denied")
    return success(data={"id": c_id})


@router.get("/{c_id}/activity")
async def get_conversation_activity(
    c_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return the current derived activity view for one session."""
    session = await SessionService.get_owned(db, current_user.id, c_id)
    if session is None:
        raise ResponseError(message="Session not found or permission denied")

    activity = await RunService.get_session_activity_view(
        db,
        session_id=c_id,
        user_id=current_user.id,
    )
    return success(
        data=SessionActivityResp(
            session_id=c_id,
            active_run_id=activity.get("active_run_id"),
            active_run_status=activity.get("active_run_status"),
            activity_state=activity.get("activity_state"),
            activity_label=activity.get("activity_label"),
            status_message=activity.get("status_message"),
            last_event_at=activity.get("last_event_at"),
            last_activity_at=activity.get("last_activity_at"),
            seconds_since_activity=activity.get("seconds_since_activity"),
            is_stalled=bool(activity.get("is_stalled")),
            stale_after_seconds=activity.get("stale_after_seconds"),
        )
    )
