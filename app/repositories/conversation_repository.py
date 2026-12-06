"""Data access for conversations and their messages."""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ChatMessage, Conversation, MessageRole


class ConversationRepository:
    """Reads and writes chat history."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def store_exchange(
        self, conversation_id: uuid.UUID, *, question: str, answer: str, metadata: dict[str, Any]
    ) -> None:
        """Commit both messages together and roll back if writing or committing fails.

        Precondition: the session has no active transaction (`begin()` raises
        otherwise). `RagPipeline` commits its read transaction before the
        model call, which is what satisfies it.
        """
        async with self._session.begin():
            conversation = await self.get_or_create(conversation_id)
            await self.add_exchange(
                conversation, question=question, answer=answer, metadata=metadata
            )

    async def get_or_create(self, conversation_id: uuid.UUID) -> Conversation:
        """Fetch a conversation, creating it if the id is new.

        The client supplies the id, so an unknown one means a new conversation
        rather than an error: rejecting it would force a separate "create
        conversation" round trip for no benefit.
        """
        existing = await self._session.get(Conversation, conversation_id)
        if existing is not None:
            return existing

        conversation = Conversation(id=conversation_id)
        self._session.add(conversation)
        await self._session.flush()
        return conversation

    async def add_exchange(
        self,
        conversation: Conversation,
        *,
        question: str,
        answer: str,
        metadata: dict[str, Any],
    ) -> None:
        """Record one question and its answer.

        Stored together because a question without its answer is not useful
        history, and the two are only ever written as a pair.
        """
        self._session.add(
            ChatMessage(
                conversation_id=conversation.id,
                role=MessageRole.USER,
                content=question,
                message_metadata={},
            )
        )
        self._session.add(
            ChatMessage(
                conversation_id=conversation.id,
                role=MessageRole.ASSISTANT,
                content=answer,
                message_metadata=metadata,
            )
        )
        await self._session.flush()

    async def list_messages(self, conversation_id: uuid.UUID) -> list[ChatMessage]:
        """Return a conversation's messages in order."""
        result = await self._session.execute(
            select(ChatMessage)
            .where(ChatMessage.conversation_id == conversation_id)
            .order_by(ChatMessage.created_at)
        )
        return list(result.scalars())
