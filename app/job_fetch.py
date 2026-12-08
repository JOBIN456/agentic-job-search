import json
import os
import re
import time
from typing import TypedDict

import requests
from dotenv import load_dotenv
from langchain_core.output_parsers import PydanticOutputParser
from langchain_groq import ChatGroq
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

load_dotenv()

JSEARCH_URL = "https://api.openwebninja.com/jsearch/search-v2"


class JobItemSummary(BaseModel):
    title: str = Field(description="Job title")
    company: str = Field(description="Employer name")
    location: str = Field(description="Location and remote status")
    experience_required: str = Field(description="Years of experience if mentioned, else 'Not specified'")
    key_skills: list[str] = Field(description="Top 5-7 technical skills required")
    summary: str = Field(description="2-sentence summary of the role and responsibilities")
    apply_link: str = Field(description="Direct apply URL")


class JSearchSummary(BaseModel):
    total_jobs: int = Field(description="Total number of jobs analyzed")
    overall_summary: str = Field(description="High-level summary of trends, common skills, and seniority across all jobs")
    jobs: list[JobItemSummary] = Field(description="Concise summary for each job")


parser = PydanticOutputParser(pydantic_object=JSearchSummary)


class JobSummaryState(TypedDict):
    raw_jobs: list[dict]
    cleaned_jobs: list[dict]
    groq_api_key: str
    summary: JSearchSummary | None


def _preprocess_jobs(state: JobSummaryState) -> dict:
    """Extract essential fields and trim long descriptions to fit LLM context."""
    cleaned = []
    for job in state["raw_jobs"][:10]:
        cleaned.append({
            "job_title": job.get("job_title"),
            "employer_name": job.get("employer_name"),
            "job_location": job.get("job_location"),
            "job_is_remote": job.get("job_is_remote"),
            "job_employment_type": job.get("job_employment_type"),
            "job_posted_at": job.get("job_posted_at"),
            "job_salary": job.get("job_salary_string") or job.get("job_salary"),
            "job_apply_link": job.get("job_apply_link"),
            "job_description": (job.get("job_description") or "")[:1200],
        })
    return {"cleaned_jobs": cleaned}


def _extract_json_text(text: str) -> str:
    cleaned = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL).strip()
    if "```" in cleaned:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
    return cleaned


def _fallback_job_summary(job: dict) -> JobItemSummary:
    desc = (job.get("job_description") or "").strip().replace("\n", " ")
    return JobItemSummary(
        title=job.get("job_title") or "Untitled Role",
        company=job.get("employer_name") or "Unknown Company",
        location=job.get("job_location") or ("Remote" if job.get("job_is_remote") else "Not specified"),
        experience_required="Not specified",
        key_skills=[],
        summary=(desc[:220] + "...") if len(desc) > 220 else (desc or "No description provided."),
        apply_link=job.get("job_apply_link") or "",
    )


def _summarize_jobs(state: JobSummaryState) -> dict:
    """Use Groq LLM + PydanticOutputParser in small batches to summarize jobs reliably."""
    llm = ChatGroq(
        model="openai/gpt-oss-20b",
        api_key=state["groq_api_key"],
        temperature=0,
        max_tokens=2048,
    )
    json_llm = llm.bind(response_format={"type": "json_object"})

    all_jobs: list[JobItemSummary] = []
    batch_size = 5
    cleaned = state["cleaned_jobs"]

    for i in range(0, len(cleaned), batch_size):
        batch = cleaned[i : i + batch_size]
        prompt = (
            "You are a technical career assistant. Summarize these JSearch API job listings.\n"
            "Return ONLY a JSON object with a single key \"jobs\" containing a list of objects with keys:\n"
            "title, company, location, experience_required, key_skills (list of 3-5 strings), summary (1-2 sentences), apply_link.\n\n"
            f"Jobs JSON:\n{json.dumps(batch, indent=2)}"
        )
        try:
            response = json_llm.invoke(prompt)
            raw_text = _extract_json_text(response.content)
            data = json.loads(raw_text)
            for item in data.get("jobs", []):
                all_jobs.append(JobItemSummary(**item))
        except Exception:
            for job in batch:
                all_jobs.append(_fallback_job_summary(job))

    overall_summary = f"Found {len(all_jobs)} matching job(s)."
    if all_jobs:
        try:
            overview_resp = llm.invoke(
                "Write a concise 3-sentence summary of the key roles, companies, and skills across these jobs:\n"
                + json.dumps([{"title": j.title, "company": j.company, "skills": j.key_skills} for j in all_jobs])
            )
            overview_text = _extract_json_text(overview_resp.content)
            if overview_text:
                overall_summary = overview_text
        except Exception:
            pass

    return {
        "summary": JSearchSummary(
            total_jobs=len(all_jobs),
            overall_summary=overall_summary,
            jobs=all_jobs,
        )
    }


_builder = StateGraph(JobSummaryState)
_builder.add_node("preprocess_jobs", _preprocess_jobs)
_builder.add_node("summarize_jobs", _summarize_jobs)
_builder.add_edge(START, "preprocess_jobs")
_builder.add_edge("preprocess_jobs", "summarize_jobs")
_builder.add_edge("summarize_jobs", END)
job_summary_graph = _builder.compile()


def _parse_years_of_experience(experience: str | None) -> int | None:
    if not experience:
        return None
    match = re.search(r"\d+", str(experience))
    return int(match.group()) if match else None


def fetch_and_summarize_jobs(
    job_title: str,
    location: str,
    experience: str | None = None,
    groq_api_key: str | None = None,
) -> dict:
    """Fetch matching jobs from JSearch API using user details and summarize them with LangGraph."""
    jsearch_key = os.getenv("X-API-Key")
    if not jsearch_key:
        raise ValueError("X-API-Key is not configured in .env")

    effective_groq_key = groq_api_key or os.getenv("GROQ_API_KEY")
    if not effective_groq_key:
        raise ValueError("GROQ_API_KEY is not configured")

    query = f"{job_title} jobs in {location}" if location else f"{job_title} jobs"
    params = {
        "query": query,
        "job_title": job_title,
        "location": location or "Anywhere",
        "location_type": "ANY",
    }
    years = _parse_years_of_experience(experience)
    if years is not None:
        params["years_of_experience"] = years

    try:
        payload = None
        for attempt in range(2):
            try:
                response = requests.get(
                    JSEARCH_URL,
                    params=params,
                    headers={"X-API-Key": jsearch_key},
                    timeout=(10, 60),
                )
                response.raise_for_status()
                payload = response.json()
                break
            except requests.exceptions.Timeout:
                if attempt == 1:
                    raise
                time.sleep(1)
    except Exception as e:
        raise RuntimeError(f"JSearch API error: {e}") from e

    raw_jobs = payload.get("data", {}).get("jobs", [])

    if not raw_jobs:
        return {
            "total_jobs": 0,
            "overall_summary": f"No jobs found for '{job_title}' in '{location or 'Anywhere'}'.",
            "jobs": [],
        }

    try:
        result = job_summary_graph.invoke({
            "raw_jobs": raw_jobs,
            "cleaned_jobs": [],
            "groq_api_key": effective_groq_key,
            "summary": None,
        })
    except Exception as e:
        raise RuntimeError(f"Groq API error: {e}") from e

    return result["summary"].model_dump()

