"""
Job tracker - local FastAPI app.

Run:  uvicorn app:app --reload --port 8000
Then: http://localhost:8000
"""

import csv
import io
import os
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import db
import extractors

load_dotenv()

STATIC_DIR = Path(__file__).parent / "static"

app = FastAPI(title="Job Tracker", docs_url="/api/docs")

# Create the table at import time rather than on a startup hook, so the app
# is usable however it's launched (uvicorn, gunicorn, an embedded test client).
db.init()


# ---------------------------------------------------------------- schemas

class AddByLink(BaseModel):
    url: str = Field(min_length=4)


class AddByPaste(BaseModel):
    url: str = ""
    text: str = Field(min_length=40)


class StatusPatch(BaseModel):
    status: str


class FieldsPatch(BaseModel):
    title: str | None = None
    company: str | None = None
    location: str | None = None
    description: str | None = None
    employment_type: str | None = None
    salary: str | None = None
    notes: str | None = None


# ---------------------------------------------------------------- routes

@app.get("/api/jobs")
def list_jobs(status: str | None = None, q: str | None = None):
    return {
        "jobs": db.list_jobs(status=status, search=q),
        "counts": db.counts(),
        "statuses": db.STATUSES,
    }


@app.get("/api/jobs/{job_id}")
def get_job(job_id: int):
    job = db.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    job["history"] = db.history(job_id)
    return job


@app.post("/api/jobs", status_code=201)
def add_job(payload: AddByLink):
    existing = db.find_by_url(payload.url.strip())
    if existing:
        raise HTTPException(409, f"Already saved: {existing['title'] or existing['url']}")

    try:
        job = extractors.extract(payload.url)
    except extractors.ExtractionError as e:
        raise HTTPException(422, str(e)) from e

    saved = db.insert(job.to_dict())
    saved["missing"] = job.missing
    return saved


@app.post("/api/jobs/paste", status_code=201)
def add_pasted(payload: AddByPaste):
    url = payload.url.strip()
    if url and db.find_by_url(url):
        raise HTTPException(409, "That link is already saved")

    try:
        job = extractors.extract_from_text(url, payload.text)
    except extractors.ExtractionError as e:
        raise HTTPException(422, str(e)) from e

    # Pasted jobs may have no link; the url column is UNIQUE so synthesise one.
    if not url:
        job.url = f"pasted:{abs(hash(payload.text[:500]))}"

    saved = db.insert(job.to_dict())
    saved["missing"] = job.missing
    return saved


@app.get("/api/statuses")
def statuses():
    """The pipeline, so the frontend renders from the same source as the DB."""
    return {"statuses": db.STATUSES}


@app.patch("/api/jobs/{job_id}/status")
def patch_status(job_id: int, payload: StatusPatch):
    if payload.status not in db.STATUS_KEYS:
        raise HTTPException(
            400, f"status must be one of {', '.join(db.STATUS_KEYS)}"
        )
    job = db.set_status(job_id, payload.status)
    if not job:
        raise HTTPException(404, "Job not found")
    job["history"] = db.history(job_id)
    return job


@app.patch("/api/jobs/{job_id}")
def patch_fields(job_id: int, payload: FieldsPatch):
    if not db.get(job_id):
        raise HTTPException(404, "Job not found")
    return db.update_fields(job_id, payload.model_dump(exclude_none=True))


@app.delete("/api/jobs/{job_id}", status_code=204)
def remove_job(job_id: int):
    if not db.delete(job_id):
        raise HTTPException(404, "Job not found")


@app.get("/api/export.csv")
def export_csv():
    buf = io.StringIO()
    cols = ["id", "title", "company", "location", "status", "applied_at",
            "employment_type", "salary", "url", "source", "created_at",
            "updated_at", "notes"]
    writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(db.list_jobs())
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="jobs.csv"'},
    )


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "database": db.DB_PATH,
        "llm_fallback": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "pipeline": list(db.STATUS_KEYS),
        **db.counts(),
    }


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
