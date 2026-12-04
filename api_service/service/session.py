"""Database service for conversation CRUD and title generation."""

import re
from uuid import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import desc, false
from sqlmodel import select
from openai import (
    AsyncOpenAI,
    APIError,
    APITimeoutError,
    APIConnectionError,
    RateLimitError,
    BadRequestError,
)
from loguru import logger

from api_service.schema.session import SessionCreateReq
from api_service.core.llm import get_title_model_name
from models.session import Session
from contracts.enums import SessionStatus
from contracts.events import sanitize_runtime_identity_text


_TITLE_MAX_CHARS = 72
_TITLE_MAX_WORDS = 6
_TITLE_MARKDOWN_RE = re.compile(
    r"(?:```|\*\*|__|^\s{0,3}(?:[-*#>]|\d+[.)])\s)",
    re.MULTILINE,
)
_TITLE_RESPONSE_PREFIX_RE = re.compile(
    r"^(?:(?:hi|hello|hey)(?=\s|$|[!,.?:;])|sure\b|of course\b|"
    r"certainly\b|here(?:'s| is)\b|i can\b|i would\b|i'd be happy\b|"
    r"let me\b|what kind\b|could you\b|would you\b|do you\b|"
    r"most likely\b|there (?:is|are)\b|tell me\b)",
    re.IGNORECASE,
)
_TITLE_LEADING_FILLER = frozenset(
    {
        "a",
        "an",
        "can",
        "could",
        "hello",
        "help",
        "hey",
        "hi",
        "how",
        "i",
        "like",
        "me",
        "please",
        "the",
        "to",
        "want",
        "what",
        "would",
        "you",
    }
)
_TITLE_ACRONYMS = frozenset(
    {"crispr", "dna", "egfp", "gfp", "hla", "pca", "pcr", "rna", "rfp"}
)
_TITLE_LOWERCASE_WORDS = frozenset(
    {"and", "for", "from", "in", "of", "on", "or", "to", "with"}
)
_TITLE_REQUEST_TARGET_RE = re.compile(
    r"\b(?P<action>assemble|clone|optimize|design|generate|create|build)\s+"
    r"(?P<target>[A-Za-z][A-Za-z0-9]*(?:\s+[A-Za-z][A-Za-z0-9]*){0,3})"
    r"(?=\s+(?:from|into|for|using|with|and|to)\b|[.,;!?]|$)",
    re.IGNORECASE,
)


def _request_target_phrase(message: str | None) -> str | None:
    """Extract a short named target from the common imperative request form.

    Title generation is allowed to be paraphrased, but it must not silently
    drop a multi-word biological target (for example ``Renilla luciferase``).
    The release workflows use an ``Assemble <target> ...`` request, so keep
    this deliberately narrow instead of guessing from arbitrary prose.
    """

    text = str(message or "").strip()
    match = _TITLE_REQUEST_TARGET_RE.search(text)
    if not match:
        return None
    phrase = " ".join(match.group("target").split()).strip()
    return phrase or None


def _title_contains_request_target(title: str, message: str | None) -> bool:
    target = _request_target_phrase(message)
    if not target:
        return True
    normalize = lambda value: re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()
    return normalize(target) in normalize(title)


def _fallback_english_title(message: str | None, fallback: str = "New Chat") -> str:
    """Derive a safe short English title when the title model misbehaves."""

    words = re.findall(r"[A-Za-z0-9]+(?:[.+/-][A-Za-z0-9]+)*", str(message or ""))
    while words and words[0].lower() in _TITLE_LEADING_FILLER:
        words.pop(0)
    words = words[:_TITLE_MAX_WORDS]
    # The creation-time fallback can be the final UI title (refinement is
    # optional). Preserve a late named target before shortening generic prose.
    # Use the same bounded request matcher as the model-title validator; this
    # only labels the conversation and never binds a scientific identity.
    target_match = _TITLE_REQUEST_TARGET_RE.search(str(message or ""))
    if target_match and not _title_contains_request_target(" ".join(words), message):
        words = [target_match.group("action"), *target_match.group("target").split()]
    if not words:
        return fallback

    formatted: list[str] = []
    for index, word in enumerate(words):
        lower = word.lower()
        if lower in _TITLE_ACRONYMS:
            formatted.append(lower.upper())
        elif index > 0 and lower in _TITLE_LOWERCASE_WORDS:
            formatted.append(lower)
        elif any(character.isupper() for character in word[1:]) or any(
            character.isdigit() for character in word
        ):
            formatted.append(word)
        else:
            formatted.append(lower.capitalize())
    while formatted and len(" ".join(formatted)) > _TITLE_MAX_CHARS:
        formatted.pop()
    return " ".join(formatted).strip() or fallback


def _native_english_title(value: str | None, fallback: str = "New Chat") -> str:
    """Accept only a one-line title, never a truncated assistant response."""

    raw_title = str(value or "").strip()
    if not raw_title or "\n" in raw_title or "\r" in raw_title:
        return fallback
    if sanitize_runtime_identity_text(raw_title) != raw_title:
        return fallback

    title = raw_title.strip(" \t`\"'“”‘’")
    has_cjk = any(
        0x3400 <= ord(character) <= 0x9FFF
        or 0xF900 <= ord(character) <= 0xFAFF
        for character in title
    )
    invalid_shape = (
        not title
        or len(title) > _TITLE_MAX_CHARS
        or len(title.split()) > _TITLE_MAX_WORDS
        or has_cjk
        or "?" in title
        or "!" in title
        or title.endswith(":")
        or _TITLE_MARKDOWN_RE.search(title) is not None
        or _TITLE_RESPONSE_PREFIX_RE.search(title) is not None
    )
    if invalid_shape:
        return fallback
    return title.rstrip(".; ") or fallback


def public_session_title(session: Session) -> str:
    """Return a safe projection for sidebar/header responses.

    Older rows may have been generated before title validation existed.  Keep
    those rows usable while preventing a historical assistant answer or a
    runtime model/provider marker from becoming visible in the UI.
    """

    fallback = _fallback_english_title(
        sanitize_runtime_identity_text(session.goal)
    )
    if str(session.title or "").strip().casefold() in {"new chat", "new session"}:
        return fallback
    return _native_english_title(session.title, fallback)


class SessionService:
    """Create, list, update, and soft-delete conversations."""

    @staticmethod
    async def get_owned(
        db: AsyncSession, user_id: UUID, session_id: UUID
    ) -> Session | None:
        """Fetch one non-deleted session owned by the caller."""
        stmt = select(Session).where(
            Session.id == session_id,
            Session.user_id == user_id,
            Session.is_deleted == false(),
        )
        result = await db.execute(stmt)
        return result.scalars().first()

    @staticmethod
    async def create(db: AsyncSession, user_id: UUID, req: SessionCreateReq) -> Session:
        """Create a new conversation session row."""
        session = Session(
            user_id=user_id,
            # Persist a usable task label with the session itself. The optional
            # LLM refinement can time out or be interrupted by an API restart;
            # neither event should leave a completed workflow named New Chat.
            title=_fallback_english_title(sanitize_runtime_identity_text(req.goal)),
            goal=req.goal,
            status=SessionStatus.PLANNING.value,
        )
        db.add(session)
        await db.flush()
        await db.refresh(session)
        return session

    @staticmethod
    async def list_by_cursor(
        db: AsyncSession, user_id: UUID, offset: int, limit: int
    ) -> tuple[list[Session], bool]:
        """List sessions using offset-based pagination for sidebar browsing."""
        filters = [Session.is_deleted == false()]
        if user_id:
            filters.append(Session.user_id == user_id)

        stmt = (
            select(Session)
            .where(*filters)
            .order_by(desc(Session.updated_at), desc(Session.id))
            .offset(offset)
            .limit(limit + 1)
        )
        result = await db.execute(stmt)
        rows = result.scalars().all()
        has_more = len(rows) > limit
        return rows[:limit], has_more

    @staticmethod
    async def generate_title(
        db: AsyncSession,
        user_id: UUID,
        session_id: UUID,
        message: str,
        llm: AsyncOpenAI,
    ) -> Session | None:
        """Generate and persist a concise session title from the first message."""
        session = (
            (
                await db.execute(
                    select(Session).where(
                        Session.id == session_id,
                        Session.user_id == user_id,
                        Session.is_deleted == false(),
                    )
                )
            )
            .scalars()
            .first()
        )
        if session is None:
            return None

        # Session titles are part of the product UI, whose runtime language is
        # English. Keep this separate LLM call deterministic even when the
        # source message is written in another language.
        source_message = str(session.goal or message).strip() or message
        lang_rule = (
            "The title MUST be one English line of at most 6 words and 72 characters. "
            "Do not use greetings, questions, explanations, lists, quotes, or Markdown."
        )
        greeting_title = "New chat"
        fallback_title = _fallback_english_title(
            sanitize_runtime_identity_text(source_message)
        )
        system_content = (
            "You are a helpful assistant that generates a concise title "
            "based on the user's input. "
            f"{lang_rule} "
            f"If the input is a simple greeting, return '{greeting_title}'. "
            "Do not answer the question, just output the title."
        )

        try:
            resp = await llm.chat.completions.create(
                model=get_title_model_name(),
                messages=[
                    {
                        "role": "system",
                        "content": system_content,
                    },
                    {"role": "user", "content": source_message[:1000]},
                ],
                temperature=0,
            )
            title = _native_english_title(
                resp.choices[0].message.content,
                fallback_title,
            )
            if not _title_contains_request_target(title, source_message):
                logger.warning(
                    "LLM title omitted the named request target; using deterministic fallback"
                )
                title = fallback_title
        except (
            APIError,
            APITimeoutError,
            APIConnectionError,
            RateLimitError,
            BadRequestError,
            AttributeError,
            IndexError,
            TypeError,
            ValueError,
        ) as e:
            logger.error(f"LLM title generation failed: {e}")
            title = fallback_title

        session.title = _native_english_title(
            title,
            _fallback_english_title(
                sanitize_runtime_identity_text(session.goal)
            ),
        )
        await db.flush()
        await db.refresh(session)
        return session

    @staticmethod
    async def update_title(
        db: AsyncSession, user_id: UUID, session_id: UUID, title: str
    ) -> Session | None:
        """Update a session title when the caller owns the session."""
        stmt = select(Session).where(
            Session.id == session_id,
            Session.user_id == user_id,
            Session.is_deleted == false(),
        )
        result = await db.execute(stmt)
        session = result.scalars().first()
        if not session:
            return None

        # Apply the same public-title boundary to user renames.  This keeps a
        # malformed assistant answer or runtime identity out of persisted
        # titles, including rows later read by older clients.
        session.title = _native_english_title(
            title,
            _fallback_english_title(
                sanitize_runtime_identity_text(session.goal)
            ),
        )
        await db.flush()
        await db.refresh(session)
        return session

    @staticmethod
    async def delete_session(db: AsyncSession, user_id: UUID, session_id: UUID) -> bool:
        """Soft-delete a session owned by the caller."""
        stmt = select(Session).where(
            Session.id == session_id,
            Session.user_id == user_id,
            Session.is_deleted == false(),
        )
        result = await db.execute(stmt)
        session = result.scalars().first()
        if not session:
            return False

        from datetime import datetime

        session.is_deleted = True
        session.deleted_at = datetime.utcnow()
        await db.flush()
        return True
