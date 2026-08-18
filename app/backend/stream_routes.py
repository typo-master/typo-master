"""
SSE streaming routes for agent chat. Sits alongside the legacy JSON chat
route so the frontend can migrate incrementally.

Kept import-light and self-contained (its own storage instance) so it does
not create a circular import with app.backend.main — the router is mounted
onto the same FastAPI app from main.py.
"""
import asyncio
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.runtime import agent_runtime
from app.backend.auth import get_current_user
from app.backend.storage import ConversationNotFoundError, MySQLStorage

router = APIRouter(prefix="/api/v1", tags=["stream"])


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_storage = MySQLStorage.from_env()


class StreamMessageRequest(BaseModel):
    message: str = Field(min_length=1, max_length=8000)


@router.post("/conversations/{conversation_id}/stream")
async def stream_message(
    conversation_id: str,
    request: StreamMessageRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
):
    if current_user is None:
        raise HTTPException(status_code=401, detail="Login required to send messages")

    messages = await asyncio.to_thread(_storage.get_conversation_messages, conversation_id)
    if messages is None:
        raise HTTPException(status_code=404, detail="conversation not found")

    try:
        await asyncio.to_thread(
            _storage.append_message,
            conversation_id,
            "user",
            request.message,
            utc_now_iso(),
        )
    except ConversationNotFoundError:
        raise HTTPException(status_code=404, detail="conversation not found")

    async def event_gen() -> AsyncIterator[str]:
        from src.agent_framework.streaming import sse_serialize

        try:
            async for event in agent_runtime.chat_stream(
                request.message,
                [*messages, {"role": "user", "content": request.message}],
                conversation_id=conversation_id,
            ):
                yield sse_serialize(event)
                # Persist assistant text once we have the final message.
                if event.get("type") == "message":
                    try:
                        await asyncio.to_thread(
                            _storage.append_message,
                            conversation_id,
                            "assistant",
                            event.get("text", ""),
                            utc_now_iso(),
                        )
                    except ConversationNotFoundError:
                        pass
        except Exception as exc:  # pragma: no cover - network/storage edge cases
            yield sse_serialize({"type": "error", "message": f"stream failed: {exc}"})

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )