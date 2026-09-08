# Job Tracker

Paste a job link, get the role, company, location and description pulled in
automatically. Move each job through the pipeline as it progresses. Everything
stays on your machine in a single SQLite file.

## Pipeline

```
To apply  ->  Applied  ->  Interviewing  ->  Offer
                                \
                                 ->  Rejected
```

Any stage can go to any other — it's a set of buckets, not a forced sequence,
so a job that goes straight from To apply to Rejected is fine. Every move is
timestamped and shown as a timeline on the job.

`applied_at` is stamped the first time a job reaches Applied and then left
alone, so moving to Interviewing three weeks later doesn't rewrite the date he
actually applied. Dragging a job back to To apply clears it.

Rejected is the one stage collapsed by default in the sidebar, since it's the
one that piles up.

### Changing the stages

Edit `STATUSES` at the top of `db.py` — one entry per stage, with its label and
colour. The API, the sidebar groups, the stage buttons, the tally and the CSV
all read from that list, so nothing else needs touching.

```python
{"key": "screening", "label": "Phone screen", "colour": "#8A5A2B",
 "is_open": True, "post_apply": True},
```

`post_apply` controls whether reaching the stage counts as having applied;
`is_open` controls whether it counts as a live lead in the header tally.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env          # optional, see below
uvicorn app:app --port 8000
```

Open http://localhost:8000

## The API key is optional

Links from these boards work with no key at all — they're read from the
company's own public JSON feed, so the data is exact rather than scraped:

| Board | Link shape |
|---|---|
| Greenhouse | `boards.greenhouse.io/{company}/jobs/{id}` |
| Lever | `jobs.lever.co/{company}/{id}` (EU tenants too) |
| Ashby | `jobs.ashbyhq.com/{company}/{id}` |
| Workable | `apply.workable.com/{company}/j/{code}/` |
| SmartRecruiters | `jobs.smartrecruiters.com/{company}/{id}-...` |

For a company running its own custom careers page, the app first looks for
schema.org `JobPosting` data in the page — most career sites publish it so
Google can index them, and it needs no key either.

Only if both of those come up empty does it fall back to Claude reading the
page, which needs `ANTHROPIC_API_KEY` in `.env`. That path costs a fraction of
a cent per job on Haiku.

## How extraction works

Four layers, first usable result wins:

1. **ATS adapter** — the company's public JSON feed. Exact data.
2. **JSON-LD** — `JobPosting` structured data embedded in the page.
3. **Claude** — reads the cleaned page text and fills the fields.
4. **Paste text** — for postings behind a login. Copy the page, paste it in,
   Claude structures it.

Each saved job records which layer read it, shown at the bottom of the reading
pane. If a parse comes back thin, the app saves what it got and flags the empty
fields rather than throwing the job away — you finish it with **Edit details**.

## Files

```
app.py            FastAPI routes
db.py             pipeline definition, schema, queries
extractors.py     the four extraction layers
static/index.html the whole frontend
jobs.db           your data (created on first run)
```

## Upgrading an existing database

Just run the new code against your old `jobs.db`. The extra table is created on
startup and any jobs saved before the pipeline existed get a backfilled first
timeline entry. Nothing is rewritten or lost.

## Data

`jobs.db` is the entire database. Copy it to back up. `.gitignore` excludes it
by default — drop that line if you want the job list versioned in the repo.
**Export** in the header writes a CSV.

## Adding another job board

Write a function in `extractors.py` that takes a URL and returns a `Job` (or
`None` if the URL isn't yours), then add it to the `ADAPTERS` tuple. Look at
`_lever` for the shape — about 25 lines.

## API

`GET /api/docs` for the interactive docs. Main routes:

```
POST   /api/jobs               {"url": "..."}      add by link
POST   /api/jobs/paste         {"text": "..."}     add by pasted text
GET    /api/jobs?status=&q=                        list, filter, search
GET    /api/statuses                               the pipeline config
PATCH  /api/jobs/{id}/status   {"status": "interviewing"}
PATCH  /api/jobs/{id}          edit fields by hand
DELETE /api/jobs/{id}
GET    /api/export.csv
```
