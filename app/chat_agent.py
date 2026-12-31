import json
import os
from typing import Literal, TypedDict

from dotenv import load_dotenv
from langchain_groq import ChatGroq
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field, ValidationError, field_validator

from job_fetch import _extract_json_text, fetch_and_summarize_jobs

load_dotenv()

CHAT_MODEL = "openai/gpt-oss-20b"
_JOB_KEYWORDS = ("job", "opening", "vacanc", "hiring", "position")
_LOCATION_KEYWORDS = ("location", "place", "city", "relocat")
_ROUTES = ("general", "job_search", "change_location")
# How many earlier messages of the conversation the model gets to see as memory.
HISTORY_TURNS = 10
# Plain answers to "do you want me to search in this place?" that need no LLM call.
_YES_WORDS = {
    "yes", "y", "yeah", "yep", "yup", "ya", "ok", "okay", "sure", "please", "yes please",
    "go", "go ahead", "do it", "search", "yes search", "of course", "alright",
}
_NO_WORDS = {
    "no", "n", "nope", "nah", "not now", "no thanks", "no thank you", "later", "cancel",
    "dont", "don't", "stop", "skip",
}


class NewLocation(BaseModel):
    """A job search location typed by the user. Must be plain text (a place name)."""

    location: str = Field(min_length=2, max_length=80)

    @field_validator("location", mode="before")
    @classmethod
    def _clean(cls, value):
        if not isinstance(value, str):
            raise ValueError("Location must be text")
        return " ".join(value.split()).strip(" .,")

    @field_validator("location")
    @classmethod
    def _text_only(cls, value: str) -> str:
        if not all(ch.isalpha() or ch in " ,.'-" for ch in value):
            raise ValueError("Location can only contain letters, spaces, commas and hyphens")
        if sum(ch.isalpha() for ch in value) < 2:
            raise ValueError("Location must be a place name")
        return value


def _valid_location(value) -> str:
    """Return the cleaned location, or "" if it is not a valid place name."""
    try:
        return NewLocation(location=value).location
    except ValidationError:
        return ""


class ChatState(TypedDict):
    message: str
    groq_api_key: str
    # Earlier turns of this conversation, oldest first: [{"role": "user" | "bot", "content": str}]
    history: list[dict]
    # True when the previous bot reply asked the user which location they want
    awaiting_location: bool
    # True when the previous bot reply asked "search for jobs in the new location?"
    awaiting_search_confirm: bool
    # Saved candidate profile values (may be empty strings)
    profile_job_title: str
    profile_location: str
    profile_experience: str | None
    # Filled by the validator node
    route: Literal["general", "job_search", "change_location", "skip_search"]
    job_title: str
    location: str  # validated place named in the message, or ""
    location_rejected: bool  # the user named a place but it failed validation
    # Filled by the change-location node
    location_changed: bool
    # Filled by the answering node
    reply: str


def _llm(state: ChatState, **kwargs) -> ChatGroq:
    return ChatGroq(model=CHAT_MODEL, api_key=state["groq_api_key"], temperature=0, **kwargs)


def _clip(text: str, max_chars: int) -> str:
    text = text or ""
    return text if len(text) <= max_chars else text[:max_chars] + " …"


def _history_messages(state: ChatState, limit: int = HISTORY_TURNS, max_chars: int = 1500) -> list:
    """Recent conversation turns as LangChain (role, content) messages."""
    return [
        ("human" if turn.get("role") == "user" else "ai", _clip(turn.get("content"), max_chars))
        for turn in (state.get("history") or [])[-limit:]
        if turn.get("content")
    ]


def _history_transcript(state: ChatState, limit: int = 6, max_chars: int = 300) -> str:
    """Short plain-text transcript of recent turns for the routing prompt."""
    lines = [
        f"{'User' if role == 'human' else 'Assistant'}: {content}"
        for role, content in _history_messages(state, limit, max_chars)
    ]
    return "\n".join(lines)


def _validate_question(state: ChatState) -> dict:
    """Classify the message and pull out any job title / location the user asked for."""
    if state["awaiting_search_confirm"]:
        # A bare yes/no to "search in the new location?" is answered without the classifier.
        answer = " ".join(state["message"].lower().replace(",", " ").split()).strip(" .!?")
        if answer in _YES_WORDS:
            return {"route": "job_search", "job_title": "", "location": "", "location_rejected": False}
        if answer in _NO_WORDS:
            return {"route": "skip_search", "job_title": "", "location": "", "location_rejected": False}

    prompt = (
        "You route messages for a job search assistant. You have no tools: never call a tool or "
        "function and never try to search yourself. Return ONLY a JSON object with keys:\n"
        '  "route": one of\n'
        '    "change_location" - the user wants to change, switch or update the place/location '
        "of their job search, whether or not they say which place.\n"
        '    "job_search" - the user wants job openings found, searched, matched or shown.\n'
        '    "general" - greetings, career advice, CV or interview questions, anything else.\n'
        '  "location": the place the user named, or "" if they did not name one. Never guess.\n'
        '  "job_title": the role the user wants, or "" if they did not name one.\n\n'
    )
    if state["awaiting_location"]:
        prompt += (
            "The assistant just asked the user which location they want. If the message is a "
            'place name, use route "change_location" with that place as "location".\n'
        )
    if state["awaiting_search_confirm"]:
        prompt += (
            "The assistant just changed the job search location and asked whether to search for "
            'jobs there. If the message agrees (in any wording), use route "job_search".\n'
        )
    transcript = _history_transcript(state)
    if transcript:
        prompt += (
            "Earlier conversation, for context only. Use it to resolve follow-ups such as "
            '"what about Dubai?" or "show more like those" (reuse the role or place discussed '
            "earlier), but classify only the new user message.\n"
            f"{transcript}\n\n"
        )
    prompt += (
        f"Saved profile: job title = {state['profile_job_title'] or 'none'}, "
        f"location = {state['profile_location'] or 'none'}\n"
        f"User message: {state['message']}"
    )
    try:
        response = _llm(state, max_tokens=512).bind(
            response_format={"type": "json_object"}
        ).invoke(prompt)
        data = json.loads(_extract_json_text(response.content))
    except Exception:
        # Classifier failed: fall back to keyword checks so requests still reach the right node.
        text = state["message"].lower()
        if state["awaiting_location"]:
            data = {"route": "change_location", "location": state["message"]}
        elif "change" in text and any(word in text for word in _LOCATION_KEYWORDS):
            data = {"route": "change_location"}
        elif any(word in text for word in _JOB_KEYWORDS):
            data = {"route": "job_search"}
        else:
            data = {"route": "general"}

    route = data.get("route") if data.get("route") in _ROUTES else "general"
    raw_location = str(data.get("location") or "").strip()
    location = _valid_location(raw_location)
    # The bot asked for a location and got something that is not a place name (e.g. "12345"):
    # send it to the change-location node so the user is told it is invalid and asked again.
    if (
        state["awaiting_location"]
        and route == "general"
        and not raw_location
        and not _valid_location(state["message"])
    ):
        route, raw_location = "change_location", state["message"]
    return {
        "route": route,
        "job_title": str(data.get("job_title") or "").strip(),
        "location": location,
        "location_rejected": bool(raw_location) and not location,
    }


def _general_node(state: ChatState) -> dict:
    """Answer general questions directly with the LLM."""
    system = (
        "You are JobFetcher Agent, a friendly career assistant. Answer concisely in Markdown. "
        "You have no tools: never call a tool or function, and answer only from your own knowledge "
        "and the earlier messages of this conversation, which you remember. "
        "Do not invent job listings; if the user wants live openings, tell them to ask for jobs "
        "by role and location (for example \"Python developer jobs in Bangalore\").\n"
        f"Candidate profile: job title = {state['profile_job_title'] or 'not set'}, "
        f"location = {state['profile_location'] or 'not set'}, "
        f"experience = {state['profile_experience'] or 'not set'}."
    )
    messages = [("system", system), *_history_messages(state), ("human", state["message"])]
    llm = _llm(state, max_tokens=1024)
    try:
        response = llm.invoke(messages)
    except Exception as e:
        # Groq rejects the request when the model tries to call a tool; retry once.
        if "tool_use_failed" not in str(e):
            raise
        response = llm.invoke(messages)
    reply = _extract_json_text(response.content)
    return {"reply": reply or "Sorry, I could not come up with an answer. Please try rephrasing."}


def _change_location_node(state: ChatState) -> dict:
    """Ask for the new location if it is missing or invalid; otherwise accept it.

    Accepting it does not search: the reply confirms the change and asks whether to search there.
    """
    if state["location"]:
        role = state["job_title"] or state["profile_job_title"]
        jobs = f"**{role}** jobs" if role else "jobs"
        reply = (
            f"Done! Your job search location is now **{state['location']}**.\n\n"
            f"Do you want me to search for {jobs} in **{state['location']}**?"
        )
        return {"reply": reply, "location_changed": True, "awaiting_location": False}

    current = state["profile_location"] or "not set"
    if state["location_rejected"]:
        reply = (
            "That does not look like a valid place name. Please send just the city or country "
            "in letters, for example *Bangalore* or *Dubai, UAE*."
        )
    else:
        reply = (
            f"Sure. Your current job search location is **{current}**. "
            "Which location should I search in instead?"
        )
    return {"reply": reply, "awaiting_location": True, "location_changed": False}


def _skip_search_node(state: ChatState) -> dict:
    """The user declined the search offered after a location change."""
    return {
        "reply": (
            f"No problem, I won't search right now. Your location stays set to "
            f"**{state['profile_location'] or 'not set'}** — just ask whenever you want jobs."
        )
    }


def _format_jobs(job_title: str, location: str, summary: dict) -> str:
    jobs = summary.get("jobs") or []
    md = f"### Jobs for **{job_title}** ({location or 'Anywhere'})\n\n"
    md += f"{summary.get('overall_summary') or ''}\n\n"
    if not jobs:
        return md + "*No job openings were returned for this query.*"

    for idx, job in enumerate(jobs, start=1):
        skills = ", ".join(job.get("key_skills") or []) or "Not listed"
        md += f"**{idx}. {job.get('title')}** — *{job.get('company')}* ({job.get('location')})\n"
        md += f"- **Experience:** {job.get('experience_required') or 'Not specified'}\n"
        md += f"- **Skills:** {skills}\n"
        md += f"- {job.get('summary')}\n"
        if job.get("apply_link"):
            md += f"- [Apply Now]({job['apply_link']})\n"
        md += "\n"
    return md.strip()


def _job_search_node(state: ChatState) -> dict:
    """Search jobs, using the place/role from the message over the saved profile."""
    job_title = state["job_title"] or state["profile_job_title"]
    location = state["location"] or state["profile_location"]

    if not job_title:
        return {
            "reply": (
                "I need a job title to search. Tell me the role (for example "
                "*\"Python developer jobs in Bangalore\"*) or add it to your "
                "[Candidate Profile](/cv_details)."
            )
        }

    try:
        summary = fetch_and_summarize_jobs(
            job_title=job_title,
            location=location,
            experience=state["profile_experience"],
            groq_api_key=state["groq_api_key"],
        )
    except Exception as e:
        return {"reply": f"**Could not fetch jobs:** {e}"}

    return {"reply": _format_jobs(job_title, location, summary)}


_builder = StateGraph(ChatState)
_builder.add_node("validate_question", _validate_question)
_builder.add_node("general", _general_node)
_builder.add_node("change_location", _change_location_node)
_builder.add_node("job_search", _job_search_node)
_builder.add_node("skip_search", _skip_search_node)
_builder.add_edge(START, "validate_question")
_builder.add_conditional_edges(
    "validate_question",
    lambda state: state["route"],
    {
        "general": "general",
        "job_search": "job_search",
        "change_location": "change_location",
        "skip_search": "skip_search",
    },
)
# Changing the location never searches by itself: the node asks first and the user's "yes"
# on the next message is routed to the job search.
_builder.add_edge("change_location", END)
_builder.add_edge("skip_search", END)
_builder.add_edge("general", END)
_builder.add_edge("job_search", END)
chat_graph = _builder.compile()


def run_chat(
    message: str,
    job_title: str = "",
    location: str = "",
    experience: str | None = None,
    groq_api_key: str | None = None,
    awaiting_location: bool = False,
    history: list[dict] | None = None,
    awaiting_search_confirm: bool = False,
) -> dict:
    """Run the chat graph.

    history is the earlier turns of the conversation (oldest first), used as chat memory.

    Returns {"reply", "route", "awaiting_location", "awaiting_search_confirm", "new_location"};
    new_location is the validated place when the user changed their search location, else None.
    awaiting_search_confirm is True when the reply asked whether to search in that new place.
    """
    effective_groq_key = groq_api_key or os.getenv("GROQ_API_KEY")
    if not effective_groq_key:
        raise ValueError("GROQ_API_KEY is not configured")

    result = chat_graph.invoke({
        "message": message,
        "groq_api_key": effective_groq_key,
        "history": history or [],
        "awaiting_location": awaiting_location,
        "awaiting_search_confirm": awaiting_search_confirm,
        "profile_job_title": job_title,
        "profile_location": location,
        "profile_experience": experience,
        "route": "general",
        "job_title": "",
        "location": "",
        "location_rejected": False,
        "location_changed": False,
        "reply": "",
    })
    changing = result["route"] == "change_location"
    asked = changing and not result["location_changed"]
    return {
        "reply": result["reply"],
        "route": result["route"],
        "awaiting_location": asked,
        "awaiting_search_confirm": changing and result["location_changed"],
        "new_location": result["location"] if result["location_changed"] else None,
    }
