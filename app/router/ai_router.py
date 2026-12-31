import os
import tempfile
from datetime import datetime, timedelta
from dotenv import load_dotenv
from fastapi import APIRouter, Form, UploadFile, File, HTTPException, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import get_db
from models import ChatConversation, ChatMessage, User
from user_auth import require_user
from ats_checker import check_ats_from_pdf
from chat_agent import HISTORY_TURNS, run_chat
from job_fetch import fetch_and_summarize_jobs
from resume_fetch import fetch_resume
from .router import _get_user_profile

load_dotenv()
effective_groq_key = os.getenv("GROQ_API_KEY")

ai_router = APIRouter()

CHAT_TITLE_MAX = 60


@ai_router.post("/api/match-jobs")
def match_jobs_for_user(
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    profile = _get_user_profile(db, user)
    if not profile:
        raise HTTPException(
            status_code=404,
            detail="Candidate profile not found. Please upload your CV and details at /cv_details first.",
        )

    job_title = (profile.job_title or "").strip()
    location = (profile.location or "").strip()
    if not job_title:
        raise HTTPException(
            status_code=400,
            detail="Job title is missing in your profile. Please update it at /cv_details.",
        )

    try:
        summary_data = fetch_and_summarize_jobs(
            job_title=job_title,
            location=location,
            experience=profile.experience,
            groq_api_key=effective_groq_key,
        )
        return {
            "success": True,
            "query": {
                "job_title": job_title,
                "location": location or "Anywhere",
                "experience": profile.experience,
            },
            "data": summary_data,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch matching jobs: {str(e)}")


class ChatMessageRequest(BaseModel):
    message: str
    conversation_id: int | None = None


class ChatLogRequest(BaseModel):
    """A user/bot exchange produced outside /chat/message (e.g. the Match Jobs button)."""

    user_message: str
    bot_reply: str
    conversation_id: int | None = None


def _iso(value) -> str | None:
    # Timestamps are stored as naive UTC; mark them so the browser converts to local time.
    return value.isoformat() + "Z" if value else None


def _conversation_json(conversation: ChatConversation) -> dict:
    return {
        "id": conversation.id,
        "title": conversation.title,
        "updated_at": _iso(conversation.updated_at),
    }


def _get_conversation(db: Session, user: User, conversation_id: int) -> ChatConversation:
    conversation = (
        db.query(ChatConversation)
        .filter(ChatConversation.id == conversation_id, ChatConversation.user_id == user.id)
        .first()
    )
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return conversation


def _save_exchange(
    db: Session,
    user: User,
    conversation: ChatConversation | None,
    user_message: str,
    bot_reply: str,
) -> ChatConversation:
    """Store one user/bot exchange, starting a new conversation when none is given."""
    now = datetime.utcnow()
    if conversation is None:
        title = " ".join(user_message.split())
        if len(title) > CHAT_TITLE_MAX:
            title = title[: CHAT_TITLE_MAX - 1].rstrip() + "…"
        conversation = ChatConversation(user_id=user.id, title=title or "New chat")
        db.add(conversation)
        db.flush()
    conversation.updated_at = now
    db.add(ChatMessage(
        conversation_id=conversation.id, role="user", content=user_message, created_at=now
    ))
    db.add(ChatMessage(
        conversation_id=conversation.id, role="bot", content=bot_reply,
        created_at=now + timedelta(milliseconds=1),
    ))
    db.commit()
    db.refresh(conversation)
    return conversation


@ai_router.get("/chat/conversations")
def list_conversations(
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    conversations = (
        db.query(ChatConversation)
        .filter(ChatConversation.user_id == user.id)
        .order_by(ChatConversation.updated_at.desc(), ChatConversation.id.desc())
        .limit(100)
        .all()
    )
    return {"conversations": [_conversation_json(c) for c in conversations]}


@ai_router.post("/chat/conversations/log")
def log_exchange(
    body: ChatLogRequest,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    user_message = body.user_message.strip()
    bot_reply = body.bot_reply.strip()
    if not user_message or not bot_reply:
        raise HTTPException(status_code=400, detail="Both messages are required.")
    conversation = (
        _get_conversation(db, user, body.conversation_id) if body.conversation_id else None
    )
    conversation = _save_exchange(db, user, conversation, user_message, bot_reply)
    return {"conversation_id": conversation.id, "title": conversation.title}


@ai_router.get("/chat/conversations/{conversation_id}")
def get_conversation(
    conversation_id: int,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    conversation = _get_conversation(db, user, conversation_id)
    messages = (
        db.query(ChatMessage)
        .filter(ChatMessage.conversation_id == conversation.id)
        .order_by(ChatMessage.created_at, ChatMessage.id)
        .all()
    )
    return {
        **_conversation_json(conversation),
        "messages": [
            {"role": m.role, "content": m.content, "created_at": _iso(m.created_at)}
            for m in messages
        ],
    }


@ai_router.delete("/chat/conversations/{conversation_id}")
def delete_conversation(
    conversation_id: int,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    conversation = _get_conversation(db, user, conversation_id)
    db.query(ChatMessage).filter(ChatMessage.conversation_id == conversation.id).delete()
    db.delete(conversation)
    db.commit()
    return {"success": True}


@ai_router.post("/chat/message")
def chat_message(
    body: ChatMessageRequest,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    message = body.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="Message is required.")

    conversation = (
        _get_conversation(db, user, body.conversation_id) if body.conversation_id else None
    )
    # Chat memory: the most recent turns of this conversation, oldest first.
    history = []
    if conversation:
        recent = (
            db.query(ChatMessage)
            .filter(ChatMessage.conversation_id == conversation.id)
            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
            .limit(HISTORY_TURNS)
            .all()
        )
        history = [{"role": m.role, "content": m.content} for m in reversed(recent)]

    profile = _get_user_profile(db, user)
    session = request.session
    # A location changed in chat is kept for this login session and overrides the profile one.
    location = session.get("chat_location") or ((profile.location if profile else "") or "").strip()
    # The "which location?" question only applies to the conversation it was asked in.
    awaiting_location = bool(conversation) and session.get("chat_awaiting_conv") == conversation.id
    # Same for the "search in the new location?" question asked after a location change.
    awaiting_search_confirm = (
        bool(conversation) and session.get("chat_confirm_conv") == conversation.id
    )
    try:
        result = run_chat(
            message=message,
            job_title=((profile.job_title if profile else "") or "").strip(),
            location=location,
            experience=profile.experience if profile else None,
            groq_api_key=effective_groq_key,
            awaiting_location=awaiting_location,
            history=history,
            awaiting_search_confirm=awaiting_search_confirm,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Chat failed: {str(e)}")

    conversation = _save_exchange(db, user, conversation, message, result["reply"])
    session["chat_awaiting_conv"] = conversation.id if result["awaiting_location"] else None
    session["chat_confirm_conv"] = conversation.id if result["awaiting_search_confirm"] else None
    if result["new_location"]:
        session["chat_location"] = result["new_location"]
    return {**result, "conversation_id": conversation.id, "title": conversation.title}


@ai_router.post("/api/ats-check")
async def ats_check_endpoint(
    jd: str = Form(...),
    cv_file: UploadFile = File(...),
    user: User = Depends(require_user),
):
    if not jd or not jd.strip():
        raise HTTPException(status_code=400, detail="Job description is required.")
    if not cv_file or not cv_file.filename:
        raise HTTPException(status_code=400, detail="CV PDF file is required.")
    if not cv_file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported for ATS checking.")

    tmp_path = None
    try:
        contents = await cv_file.read()
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
            tmp.write(contents)
            tmp_path = tmp.name

        result = check_ats_from_pdf(tmp_path, jd.strip())
        return {
            "success": True,
            "ats_score": result.get("ats_score"),
            "missing_keywords": result.get("missing_keywords", []),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"ATS check failed: {str(e)}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)

