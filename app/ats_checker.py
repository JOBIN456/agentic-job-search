from dotenv import load_dotenv
import os
from pydantic import BaseModel, Field
from langchain_community.document_loaders import PyPDFLoader
from langchain_core.output_parsers import PydanticOutputParser
from langchain_groq import ChatGroq

load_dotenv()
groq_api_key = os.getenv("GROQ_API_KEY")

llm = ChatGroq(
    model="openai/gpt-oss-20b",
    api_key=groq_api_key,
    temperature=0
)


class ATSResult(BaseModel):
    ats_score: int = Field(ge=0, le=100, description="ATS match score from 0 to 100")
    missing_keywords: list[str] = Field(description="Important keywords or skills from the JD missing in the CV")


parser = PydanticOutputParser(pydantic_object=ATSResult)


def extract_cv_from_pdf(pdf_path: str) -> str:
    """Load a PDF file and return its full text."""
    loader = PyPDFLoader(pdf_path)
    docs = loader.load()
    return "\n".join(page.page_content for page in docs)


def check_ats(cv: str, jd: str) -> dict:
    """Compare a CV against a job description and return ATS score and missing keywords."""
    prompt = f"""
You are an expert ATS (Applicant Tracking System) evaluator.
Compare the Candidate CV against the Job Description (JD), calculate an ATS match score (0-100), and list the important keywords/skills from the JD that are missing in the CV.

{parser.get_format_instructions()}

Candidate CV:
{cv}

Job Description:
{jd}
"""
    response = llm.invoke(prompt)
    result = parser.parse(response.content)
    return result.model_dump()


def check_ats_from_pdf(pdf_path: str, jd: str) -> dict:
    """Extract CV text from a PDF file and run ATS check against the JD."""
    cv_text = extract_cv_from_pdf(pdf_path)
    return check_ats(cv_text, jd)
