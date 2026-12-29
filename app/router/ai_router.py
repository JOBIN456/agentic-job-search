import os
import tempfile
from dotenv import load_dotenv
from fastapi import APIRouter, Form, UploadFile, File, HTTPException, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import get_db
from models import User
from user_auth import require_user
from ats_checker import check_ats_from_pdf
from chat_agent import run_chat
from job_fetch import fetch_and_summarize_jobs
from resume_fetch import fetch_resume
from .router import _get_user_profile

load_dotenv()
effective_groq_key = os.getenv("GROQ_API_KEY")

ai_router = APIRouter()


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

    profile = _get_user_profile(db, user)
    session = request.session
    # A location changed in chat is kept for this login session and overrides the profile one.
    location = session.get("chat_location") or ((profile.location if profile else "") or "").strip()
    try:
        result = run_chat(
            message=message,
            job_title=((profile.job_title if profile else "") or "").strip(),
            location=location,
            experience=profile.experience if profile else None,
            groq_api_key=effective_groq_key,
            awaiting_location=bool(session.get("chat_awaiting_location")),
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Chat failed: {str(e)}")

    session["chat_awaiting_location"] = result["awaiting_location"]
    if result["new_location"]:
        session["chat_location"] = result["new_location"]
    return result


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

