import json
import logging
from typing import Any

from app.core.config import settings
from app.core.database import get_db
from app.core.db_utils import get_knowledge_base_or_404, safe_commit
from app.models.conversation import ChatMessage, Conversation
from app.models.document import Document
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.rag_service import rag_service
from app.services.settings_service import typed_settings
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

router = APIRouter(prefix="/api", tags=["chat"])
logger = logging.getLogger(__name__)


@router.post("/chat", response_model=ChatResponse)
def chat(
    payload: ChatRequest,
    db: Session = Depends(get_db),
) -> ChatResponse:
    get_knowledge_base_or_404(db, payload.kb_id)

    config = typed_settings(db)
    top_k = payload.top_k if payload.top_k is not None else config["top_k"]

    conversation = _get_or_create_conversation(db, payload)
    history_messages = _load_history(db, conversation.id)

    # Commit the conversation and the user message before invoking the LLM so
    # the SQLite write lock is never held across the (possibly slow) upstream
    # call and the turn survives an answer failure.
    user_message = ChatMessage(
        conversation_id=conversation.id,
        kb_id=payload.kb_id,
        role="user",
        content=payload.question,
    )
    conversation.updated_at = func.now()
    db.add(user_message)
    safe_commit(db)

    try:
        result = rag_service.answer(
            kb_id=payload.kb_id,
            question=payload.question,
            top_k=top_k,
            score_threshold=config["score_threshold"],
            model=config["qwen_model"],
            temperature=config["temperature"],
            history=history_messages,
            mode=payload.mode,
            privacy_mode=config["privacy_mode"],
            db=db,
            channels=config["retrieval_channels"],
            injection_mode=config["injection_filter_mode"],
            injection_downweight=config["injection_downweight"],
            rerank_enabled=config["rerank_enabled"],
            context_expand_enabled=config["context_expand_enabled"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Chat answer failed for conversation id=%s", conversation.id)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not answer the question.",
        ) from exc
    usage = result.get("usage") or {}
    result["sources"] = _enrich_sources(db, result.get("sources", []))

    assistant_message = ChatMessage(
        conversation_id=conversation.id,
        kb_id=payload.kb_id,
        role="assistant",
        content=result["answer"],
        sources_json=json.dumps(result.get("sources", []), ensure_ascii=False),
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
        total_tokens=int(usage.get("total_tokens") or 0),
    )
    conversation.updated_at = func.now()
    db.add(assistant_message)
    safe_commit(db)
    db.refresh(assistant_message)

    result["conversation_id"] = conversation.id
    result["assistant_message_id"] = assistant_message.id
    return ChatResponse(**result)


def _enrich_sources(db: Session, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    document_ids = {int(source["document_id"]) for source in sources}
    if not document_ids:
        return []
    documents = {
        document.id: document
        for document in db.scalars(select(Document).where(Document.id.in_(document_ids)))
    }
    enriched = []
    for source in sources:
        item = dict(source)
        document = documents.get(int(item["document_id"]))
        item["document_title"] = document.title if document else "已删除资料"
        item["file_name"] = document.file_name if document else ""
        item["location"] = f"第 {int(item['chunk_index']) + 1} 个片段"
        item["section_path"] = str(source.get("section_path") or "")
        enriched.append(item)
    return enriched


def _load_history(db: Session, conversation_id: int) -> list[dict[str, str]]:
    history = list(
        db.scalars(
            select(ChatMessage)
            .where(ChatMessage.conversation_id == conversation_id)
            .order_by(ChatMessage.id.desc())
            .limit(settings.history_max_messages)
        )
    )
    selected: list[dict[str, str]] = []
    used_chars = 0
    for message in history:
        remaining = settings.history_max_chars - used_chars
        if remaining <= 0:
            break
        content = message.content[-remaining:]
        selected.append({"role": message.role, "content": content})
        used_chars += len(content)
    return list(reversed(selected))


def _get_or_create_conversation(db: Session, payload: ChatRequest) -> Conversation:
    if payload.conversation_id:
        conversation = db.get(Conversation, payload.conversation_id)
        if conversation is None or conversation.kb_id != payload.kb_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found.",
            )
        return conversation

    title = payload.question.strip()[:40] or "新会话"
    conversation = Conversation(kb_id=payload.kb_id, title=title)
    db.add(conversation)
    db.flush()
    return conversation
