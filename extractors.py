"""
Layered job-posting extractor.

Attempts, in order, stopping at the first that returns a usable result:

  1. ATS adapter   - Greenhouse / Lever / Ashby / Workable / SmartRecruiters.
                     These are the company's own public JSON feeds. Exact data,
                     no scraping, no auth.
  2. JSON-LD       - schema.org JobPosting embedded in the page. Most career
                     sites ship this so Google can index them.
  3. LLM           - Claude reads the cleaned page text and fills the fields.
                     Slower and costs a fraction of a cent, but catches the
                     long tail of custom career pages.

Every result carries `source` (which layer won) and `missing` (which fields
came back empty), so a thin parse is visible in the UI instead of silent.
"""

from __future__ import annotations

import html
import json
import os
import re
from dataclasses import dataclass, field, asdict
from urllib.parse import urlparse, parse_qs

import httpx
from bs4 import BeautifulSoup
from markdownify import markdownify

TIMEOUT = httpx.Timeout(20.0)

# Some career sites 403 a bare client. A normal browser UA is enough.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept-Language": "en-AU,en;q=0.9",
}

CORE_FIELDS = ("title", "company", "location", "description")


class ExtractionError(Exception):
    """Raised when every layer failed. Message is shown to the user."""


@dataclass
class Job:
    url: str
    title: str | None = None
    company: str | None = None
    location: str | None = None
    description: str | None = None
    description_html: str | None = None
    employment_type: str | None = None
    salary: str | None = None
    source: str | None = None
    missing: list[str] = field(default_factory=list)

    def core_complete(self) -> bool:
        """Enough to be worth saving without falling through to the next layer."""
        return bool(self.title and self.company and self.description)

    def finalise(self) -> "Job":
        self.missing = [f for f in CORE_FIELDS if not getattr(self, f)]
        for f in ("title", "company", "location", "employment_type", "salary"):
            v = getattr(self, f)
            if isinstance(v, str):
                setattr(self, f, v.strip() or None)
        return self

    def to_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _fetch(url: str, as_json: bool = False):
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True, headers=HEADERS) as c:
        r = c.get(url)
        r.raise_for_status()
        return r.json() if as_json else r.text


def _to_markdown(raw_html: str | None) -> str | None:
    """HTML job description -> readable markdown."""
    if not raw_html:
        return None
    # Greenhouse double-escapes its content field.
    unescaped = html.unescape(raw_html)
    md = markdownify(unescaped, heading_style="ATX", strip=["img", "a"])
    md = re.sub(r"\n{3,}", "\n\n", md).strip()
    return md or None


def _domain_to_company(url: str) -> str | None:
    """Last-resort company guess from the hostname: careers.acme.com -> Acme."""
    host = urlparse(url).netloc.lower()
    host = re.sub(r"^(www|jobs|careers|apply|boards|job-boards|talent)\.", "", host)
    parts = host.split(".")
    if not parts or not parts[0]:
        return None
    return parts[0].replace("-", " ").title()


def _clean_page_text(raw_html: str, limit: int = 18000) -> str:
    """Strip chrome so the LLM reads content, not navigation."""
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header", "form"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[:limit]


# --------------------------------------------------------------------------
# Layer 1 - ATS adapters
# --------------------------------------------------------------------------

def _greenhouse(url: str) -> Job | None:
    """boards.greenhouse.io/{token}/jobs/{id} and job-boards.greenhouse.io/..."""
    p = urlparse(url)
    if "greenhouse.io" not in p.netloc:
        return None
    m = re.search(r"/([^/]+)/jobs/(\d+)", p.path)
    if not m:
        return None
    token, job_id = m.group(1), m.group(2)

    data = _fetch(
        f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{job_id}",
        as_json=True,
    )
    content = data.get("content")
    return Job(
        url=url,
        title=data.get("title"),
        company=(data.get("company_name") or token.replace("-", " ").title()),
        location=(data.get("location") or {}).get("name"),
        description=_to_markdown(content),
        description_html=html.unescape(content) if content else None,
        source="greenhouse",
    )


def _lever(url: str) -> Job | None:
    """jobs.lever.co/{slug}/{uuid} (and the EU-hosted variant)."""
    p = urlparse(url)
    if "lever.co" not in p.netloc:
        return None
    parts = [s for s in p.path.split("/") if s]
    if len(parts) < 2:
        return None
    slug, posting_id = parts[0], parts[1]

    # Lever runs a separate EU region for some tenants.
    api_host = "api.eu.lever.co" if ".eu." in p.netloc else "api.lever.co"
    data = _fetch(
        f"https://{api_host}/v0/postings/{slug}/{posting_id}?mode=json", as_json=True
    )

    cats = data.get("categories") or {}
    # Lever splits the posting across description + lists + additional.
    chunks = [data.get("description") or ""]
    for lst in data.get("lists") or []:
        chunks.append(f"<h3>{lst.get('text','')}</h3>{lst.get('content','')}")
    chunks.append(data.get("additional") or "")
    body = "\n".join(c for c in chunks if c)

    return Job(
        url=url,
        title=data.get("text"),
        company=slug.replace("-", " ").title(),
        location=cats.get("location") or data.get("workplaceType"),
        description=_to_markdown(body),
        description_html=body or None,
        employment_type=cats.get("commitment"),
        salary=(data.get("salaryRange") or {}).get("text") if isinstance(data.get("salaryRange"), dict) else None,
        source="lever",
    )


def _ashby(url: str) -> Job | None:
    """jobs.ashbyhq.com/{slug}/{uuid} - board endpoint returns all jobs."""
    p = urlparse(url)
    if "ashbyhq.com" not in p.netloc:
        return None
    parts = [s for s in p.path.split("/") if s]
    if len(parts) < 2:
        return None
    slug, job_id = parts[0], parts[1]

    data = _fetch(
        f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
        "?includeCompensation=true",
        as_json=True,
    )
    match = next((j for j in data.get("jobs", []) if j.get("id") == job_id), None)
    if not match:
        return None

    body = match.get("descriptionHtml")
    comp = match.get("compensation") or {}
    return Job(
        url=url,
        title=match.get("title"),
        company=(data.get("name") or slug.replace("-", " ").title()),
        location=match.get("location"),
        description=_to_markdown(body),
        description_html=body,
        employment_type=match.get("employmentType"),
        salary=comp.get("compensationTierSummary"),
        source="ashby",
    )


def _workable(url: str) -> Job | None:
    """apply.workable.com/{slug}/j/{shortcode}/"""
    p = urlparse(url)
    if "workable.com" not in p.netloc:
        return None
    m = re.search(r"/([^/]+)/j/([A-Z0-9]+)", p.path, re.I)
    if not m:
        return None
    slug, shortcode = m.group(1), m.group(2).upper()

    data = _fetch(
        f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true",
        as_json=True,
    )
    jobs = data.get("jobs", []) if isinstance(data, dict) else []
    match = next((j for j in jobs if (j.get("shortcode") or "").upper() == shortcode), None)
    if not match:
        return None

    body = match.get("description") or ""
    if match.get("requirements"):
        body += "<h3>Requirements</h3>" + match["requirements"]
    if match.get("benefits"):
        body += "<h3>Benefits</h3>" + match["benefits"]

    return Job(
        url=url,
        title=match.get("title"),
        company=(data.get("name") or slug.replace("-", " ").title()),
        location=match.get("location", {}).get("location_str") if isinstance(match.get("location"), dict) else match.get("location"),
        description=_to_markdown(body),
        description_html=body or None,
        employment_type=match.get("employment_type"),
        source="workable",
    )


def _smartrecruiters(url: str) -> Job | None:
    """jobs.smartrecruiters.com/{company}/{numericId}-{slug}"""
    p = urlparse(url)
    if "smartrecruiters.com" not in p.netloc:
        return None
    m = re.search(r"/([^/]+)/(\d+)", p.path)
    if not m:
        return None
    company, posting_id = m.group(1), m.group(2)

    data = _fetch(
        f"https://api.smartrecruiters.com/v1/companies/{company}/postings/{posting_id}",
        as_json=True,
    )
    sections = ((data.get("jobAd") or {}).get("sections")) or {}
    body = "".join(
        (sections.get(k) or {}).get("text", "")
        for k in ("companyDescription", "jobDescription", "qualifications", "additionalInformation")
    )
    loc = data.get("location") or {}
    loc_str = ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x)

    return Job(
        url=url,
        title=data.get("name"),
        company=(data.get("company") or {}).get("name") or company,
        location=loc_str or None,
        description=_to_markdown(body),
        description_html=body or None,
        employment_type=(data.get("typeOfEmployment") or {}).get("label"),
        source="smartrecruiters",
    )


ADAPTERS = (_greenhouse, _lever, _ashby, _workable, _smartrecruiters)


# --------------------------------------------------------------------------
# Layer 2 - schema.org JobPosting (JSON-LD)
# --------------------------------------------------------------------------

def _walk_for_jobposting(node):
    """JSON-LD is often wrapped in @graph or an array. Find the JobPosting."""
    if isinstance(node, dict):
        types = node.get("@type")
        types = types if isinstance(types, list) else [types]
        if "JobPosting" in types:
            return node
        for key in ("@graph", "itemListElement", "mainEntity"):
            if key in node:
                found = _walk_for_jobposting(node[key])
                if found:
                    return found
    elif isinstance(node, list):
        for item in node:
            found = _walk_for_jobposting(item)
            if found:
                return found
    return None


def _format_jsonld_location(posting: dict) -> str | None:
    raw = posting.get("jobLocation")
    entries = raw if isinstance(raw, list) else [raw]
    out = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        addr = e.get("address")
        if isinstance(addr, dict):
            bits = [
                addr.get("addressLocality"),
                addr.get("addressRegion"),
                addr.get("addressCountry") if isinstance(addr.get("addressCountry"), str)
                else (addr.get("addressCountry") or {}).get("name"),
            ]
            joined = ", ".join(b for b in bits if b)
            if joined:
                out.append(joined)
        elif isinstance(addr, str):
            out.append(addr)
    if not out and posting.get("jobLocationType") == "TELECOMMUTE":
        return "Remote"
    return "; ".join(dict.fromkeys(out)) or None


def _format_jsonld_salary(posting: dict) -> str | None:
    bs = posting.get("baseSalary")
    if not isinstance(bs, dict):
        return None
    val = bs.get("value")
    if not isinstance(val, dict):
        return None
    currency = bs.get("currency") or val.get("currency") or ""
    unit = (val.get("unitText") or "").lower()
    if val.get("minValue") and val.get("maxValue"):
        amount = f"{val['minValue']:,} - {val['maxValue']:,}"
    elif val.get("value"):
        amount = f"{val['value']:,}"
    else:
        return None
    return " ".join(x for x in (currency, amount, f"per {unit}" if unit else "") if x)


def _jsonld(url: str, page_html: str) -> Job | None:
    soup = BeautifulSoup(page_html, "html.parser")
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        posting = _walk_for_jobposting(data)
        if not posting:
            continue

        org = posting.get("hiringOrganization")
        company = org.get("name") if isinstance(org, dict) else (org if isinstance(org, str) else None)
        emp = posting.get("employmentType")
        if isinstance(emp, list):
            emp = ", ".join(str(e) for e in emp)
        body = posting.get("description")

        return Job(
            url=url,
            title=posting.get("title"),
            company=company,
            location=_format_jsonld_location(posting),
            description=_to_markdown(body),
            description_html=html.unescape(body) if body else None,
            employment_type=emp,
            salary=_format_jsonld_salary(posting),
            source="json-ld",
        )
    return None


# --------------------------------------------------------------------------
# Layer 3 - LLM
# --------------------------------------------------------------------------

LLM_SYSTEM = """You extract structured data from job postings.

Return ONLY a JSON object, no markdown fences, no preamble, with exactly these keys:
  title            - the job title alone, no company or location mixed in
  company          - the hiring company (not the job board or ATS vendor)
  location         - as written on the posting, e.g. "Melbourne, VIC, Australia" or "Remote"
  employment_type  - e.g. "Full-time", "Contract", "Internship"
  salary           - pay range exactly as stated
  description      - the full posting body as clean markdown: responsibilities,
                     requirements, benefits. Exclude site navigation, cookie
                     banners, equal-opportunity boilerplate and "apply now" chrome.

Use null for any field the text does not state. Never invent a value."""


def _llm(url: str, text: str, model: str | None = None) -> Job | None:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return None

    from anthropic import Anthropic

    client = Anthropic(api_key=api_key)
    resp = client.messages.create(
        model=model or os.environ.get("JOB_TRACKER_MODEL", "claude-haiku-4-5-20251001"),
        max_tokens=4000,
        system=LLM_SYSTEM,
        messages=[{
            "role": "user",
            "content": f"Source URL: {url}\n\nPage content:\n\n{text}",
        }],
    )

    raw = "".join(b.text for b in resp.content if b.type == "text").strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None

    return Job(
        url=url,
        title=data.get("title"),
        company=data.get("company"),
        location=data.get("location"),
        description=data.get("description"),
        employment_type=data.get("employment_type"),
        salary=data.get("salary"),
        source="llm",
    )


# --------------------------------------------------------------------------
# orchestration
# --------------------------------------------------------------------------

def extract(url: str) -> Job:
    """Run the layers in order and return the first usable result."""
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    attempts: list[str] = []

    # Layer 1 - exact ATS data.
    for adapter in ADAPTERS:
        try:
            job = adapter(url)
        except httpx.HTTPStatusError as e:
            attempts.append(f"{adapter.__name__.strip('_')} returned {e.response.status_code}")
            continue
        except Exception as e:
            attempts.append(f"{adapter.__name__.strip('_')} failed: {type(e).__name__}")
            continue
        if job and job.core_complete():
            return job.finalise()

    # Fetch the page once and share it between layers 2 and 3.
    try:
        page_html = _fetch(url)
    except Exception as e:
        raise ExtractionError(
            f"Couldn't load that page ({type(e).__name__}). "
            "If the posting is behind a login, use Paste instead."
        ) from e

    # Layer 2 - structured data the site publishes for search engines.
    try:
        job = _jsonld(url, page_html)
        if job and job.core_complete():
            return job.finalise()
    except Exception as e:
        attempts.append(f"json-ld failed: {type(e).__name__}")
        job = None

    partial = job  # keep it; the LLM result may be worse

    # Layer 3 - let Claude read it.
    text = _clean_page_text(page_html)
    try:
        llm_job = _llm(url, text)
    except Exception as e:
        attempts.append(f"llm failed: {type(e).__name__}")
        llm_job = None

    if llm_job and llm_job.core_complete():
        return llm_job.finalise()

    # Nothing was complete. Return the best partial rather than nothing —
    # a half-filled card the client can finish by hand beats an error.
    best = llm_job or partial
    if best:
        best.company = best.company or _domain_to_company(url)
        return best.finalise()

    detail = "; ".join(attempts) if attempts else "no structured job data on the page"
    raise ExtractionError(
        f"Couldn't read a job posting from that link ({detail}). "
        "Use Paste to add it by hand."
    )


def extract_from_text(url: str, raw_text: str) -> Job:
    """Manual fallback: client copies the posting, Claude structures it."""
    job = _llm(url or "pasted", raw_text)
    if not job:
        raise ExtractionError(
            "Couldn't parse that text. Check ANTHROPIC_API_KEY is set in .env."
        )
    job.source = "paste"
    if not job.description:
        job.description = raw_text.strip()
    return job.finalise()
