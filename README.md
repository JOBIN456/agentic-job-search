# JobFetcher Agent

An AI job search assistant built with FastAPI, LangGraph and Groq. Upload your CV, then chat with an agent that finds live job openings for you.

## What it does

- **Chat agent** – ask for jobs in plain language, such as "Python developer jobs in Bangalore", or ask general career and interview questions.
- **Change job location** – tell the agent to change your search location and it searches again in the new place.
- **Match jobs to my CV** – one click finds live openings for the job title, location and experience in your profile.
- **ATS checker** – upload a CV and a job description to get an ATS score and the keywords your CV is missing.
- **Candidate profile** – save your details and CV.
- **Admin panel** – create, edit and delete user accounts.

## Run it

```bash
pip install -r requirements.txt
cd app
fastapi dev main.py
```

Add `GROQ_API_KEY` and `X-API-Key` (JSearch) to a `.env` file in the project root first.
