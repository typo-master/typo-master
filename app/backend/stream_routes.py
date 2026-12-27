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
from app.backend.auth import get_current_user, load_user_github_token
from app.backend.storage import ConversationNotFoundError, MySQLStorage

router = APIRouter(prefix="/api/v1", tags=["stream"])


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_storage = MySQLStorage.from_env()


class StreamMessageRequest(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    llm_config: Optional[Dict[str, Any]] = None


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
    # The turn's own timestamp, taken when the request arrived, so a served
    # question is stamped before its reply rather than after.
    user_message_at = utc_now_iso()

    # Act as the logged-in user so tools opened inside the loop run with their
    # own GitHub permissions rather than a shared server token.
    user_github_token = None
    try:
        user_github_token = await load_user_github_token(_storage, current_user["user_id"])
    except Exception:  # pragma: no cover - token load is best effort
        user_github_token = None

    async def event_gen() -> AsyncIterator[str]:
        from src.agent_framework.streaming import sse_serialize

        def record_usage(record: Dict[str, Any], credential, conversation: str) -> None:
            # The sink runs inside the event loop; storage is blocking, so hand
            # it to a thread. A failure here must never break the stream.
            try:
                _storage.record_llm_usage(record)
            except Exception:  # pragma: no cover - billing must not break chat
                import logging

                logging.getLogger("typomaster.backend").exception(
                    "failed to record platform LLM usage"
                )

        try:
            async for event in agent_runtime.chat_stream(
                request.message,
                [*messages, {"role": "user", "content": request.message}],
                conversation_id=conversation_id,
                llm_config=request.llm_config,
                github_token=user_github_token,
                llm_user_id=current_user["user_id"],
                usage_sink=record_usage,
                quota_storage=_storage,
            ):
                yield sse_serialize(event)
                # The question is saved only once the request was actually
                # served. The JSON route made this fix first (prod 2026-12-27);
                # the stream route kept saving the prompt up front, so a refused
                # question sat in the history with no reply and was answered
                # together with the next one that got through.
                if event.get("type") == "message":
                    try:
                        await asyncio.to_thread(
                            _storage.append_message,
                            conversation_id,
                            "user",
                            request.message,
                            user_message_at,
                        )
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
