"""
job_searcher.py — Job discovery scrapers: Greenhouse, Lever, Workday, LinkedIn, Google Jobs.
"""

import json
import logging
import random
import re
import time
from typing import Optional
from urllib.parse import urlencode, urlparse

import requests
from bs4 import BeautifulSoup

from job_hunter import Job

logger = logging.getLogger(__name__)

# Shared session with a browser-like UA
_SESSION = requests.Session()
_SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
})

_RATE_LIMIT_DELAY = 1.5   # seconds between requests (polite minimum)


def _get(url: str, **kwargs) -> Optional[requests.Response]:
    """GET with basic error handling. Returns None on failure."""
    try:
        resp = _SESSION.get(url, timeout=20, **kwargs)
        resp.raise_for_status()
        return resp
    except requests.HTTPError as e:
        logger.warning("HTTP %s for %s", e.response.status_code, url)
        return None
    except requests.RequestException as e:
        logger.warning("Request failed for %s: %s", url, e)
        return None


def _sleep():
    time.sleep(_RATE_LIMIT_DELAY + random.uniform(0, 0.5))


# ---------------------------------------------------------------------------
# Greenhouse
# ---------------------------------------------------------------------------

def scrape_greenhouse(company: dict) -> list[Job]:
    """
    Fetch all jobs from the Greenhouse public API.
    https://boards.greenhouse.io/{token}/jobs.json
    """
    token = company.get("board_token", "")
    if not token:
        logger.warning("Greenhouse company %s missing board_token", company.get("name"))
        return []

    url = f"https://boards.greenhouse.io/{token}/jobs.json?content=true"
    resp = _get(url)
    if not resp:
        logger.warning("Greenhouse: could not reach board for %s", company.get("name"))
        return []

    try:
        data = resp.json()
    except json.JSONDecodeError:
        logger.warning("Greenhouse: invalid JSON for %s", company.get("name"))
        return []

    jobs = []
    for raw in data.get("jobs", []):
        title = raw.get("title", "")
        job_url = raw.get("absolute_url", "")
        location = raw.get("location", {}).get("name", "")
        description = BeautifulSoup(
            raw.get("content", ""), "html.parser"
        ).get_text(separator=" ", strip=True)
        posted_at = raw.get("updated_at", "")

        job = Job(
            id=Job.make_id(company["name"], title, job_url),
            title=title,
            company=company["name"],
            url=job_url,
            description=description[:8000],
            source="greenhouse",
            location=location,
            posted_date=posted_at[:10] if posted_at else None,
        )
        jobs.append(job)

    logger.info("Greenhouse %s: found %d jobs", company["name"], len(jobs))
    _sleep()
    return jobs


# ---------------------------------------------------------------------------
# Lever
# ---------------------------------------------------------------------------

def scrape_lever(company: dict) -> list[Job]:
    """
    Fetch all jobs from the Lever public API.
    https://api.lever.co/v0/postings/{company}?mode=json
    """
    token = company.get("board_token", "")
    if not token:
        logger.warning("Lever company %s missing board_token", company.get("name"))
        return []

    url = f"https://api.lever.co/v0/postings/{token}?mode=json"
    resp = _get(url)
    if not resp:
        logger.warning("Lever: could not reach board for %s", company.get("name"))
        return []

    try:
        data = resp.json()
    except json.JSONDecodeError:
        logger.warning("Lever: invalid JSON for %s", company.get("name"))
        return []

    jobs = []
    for raw in (data if isinstance(data, list) else []):
        title = raw.get("text", "")
        job_url = raw.get("hostedUrl", raw.get("applyUrl", ""))
        location_obj = raw.get("categories", {})
        location = location_obj.get("location", raw.get("workplaceType", ""))
        posted_ts = raw.get("createdAt")
        posted_date = None
        if posted_ts:
            try:
                from datetime import datetime
                posted_date = datetime.utcfromtimestamp(posted_ts / 1000).strftime("%Y-%m-%d")
            except Exception:
                pass

        # Build description from lists
        desc_parts = []
        for section in raw.get("lists", []):
            desc_parts.append(section.get("text", ""))
            for item in section.get("content", "").split("<li>"):
                clean = BeautifulSoup(item, "html.parser").get_text(strip=True)
                if clean:
                    desc_parts.append(f"• {clean}")
        for key in ("descriptionBody", "description"):
            if raw.get(key):
                desc_parts.append(
                    BeautifulSoup(raw[key], "html.parser").get_text(separator=" ", strip=True)
                )

        description = "\n".join(desc_parts)

        job = Job(
            id=Job.make_id(company["name"], title, job_url),
            title=title,
            company=company["name"],
            url=job_url,
            description=description[:8000],
            source="lever",
            location=location,
            posted_date=posted_date,
        )
        jobs.append(job)

    logger.info("Lever %s: found %d jobs", company["name"], len(jobs))
    _sleep()
    return jobs


# ---------------------------------------------------------------------------
# Workday
# ---------------------------------------------------------------------------

def scrape_workday(company: dict) -> list[Job]:
    """
    Attempt to scrape Workday career pages.
    Workday has no public API — parses embedded JSON or HTML job cards.
    Results are best-effort; apply_status is always set to manual_required.
    """
    careers_url = company.get("careers_url", "")
    if not careers_url:
        logger.warning("Workday company %s missing careers_url", company.get("name"))
        return []

    resp = _get(careers_url)
    if not resp:
        logger.warning("Workday: could not reach %s for %s", careers_url, company.get("name"))
        return []

    jobs = []

    # Strategy 1: look for embedded JSON in <script> tags
    soup = BeautifulSoup(resp.text, "html.parser")
    for script in soup.find_all("script", type="application/json"):
        try:
            data = json.loads(script.string or "")
            postings = _extract_workday_jobs_from_json(data)
            jobs.extend(postings)
        except (json.JSONDecodeError, AttributeError):
            continue

    # Strategy 2: parse HTML job card elements
    if not jobs:
        for card in soup.select("li[class*='job'], div[class*='job-listing'], article[class*='job']"):
            title_el = card.find(["h2", "h3", "a"])
            title = title_el.get_text(strip=True) if title_el else ""
            link_el = card.find("a", href=True)
            href = link_el["href"] if link_el else careers_url
            if not href.startswith("http"):
                base = "{uri.scheme}://{uri.netloc}".format(uri=urlparse(careers_url))
                href = base + href
            if not title:
                continue
            jobs.append(Job(
                id=Job.make_id(company["name"], title, href),
                title=title,
                company=company["name"],
                url=href,
                description="",
                source="workday",
                location="",
                apply_status="manual_required",
            ))

    # Mark all Workday jobs as manual_required
    for j in jobs:
        j.apply_status = "manual_required"

    logger.info("Workday %s: found %d jobs (all manual_required)", company["name"], len(jobs))
    if not jobs:
        logger.warning("Workday: no jobs found for %s — page may be JS-rendered", company.get("name"))
    _sleep()
    return jobs


def _extract_workday_jobs_from_json(data, depth=0) -> list[Job]:
    """Recursively hunt for job-like dicts in embedded Workday JSON."""
    results = []
    if depth > 8:
        return results
    if isinstance(data, dict):
        title = data.get("title") or data.get("jobTitle") or data.get("name")
        url = data.get("url") or data.get("externalPath") or data.get("jobPostingId")
        if title and url:
            if not url.startswith("http"):
                url = "https://myworkdayjobs.com" + url
            results.append(Job(
                id=Job.make_id("workday", title, url),
                title=title,
                company="",
                url=url,
                description=str(data.get("description", ""))[:4000],
                source="workday",
                location=str(data.get("locations", data.get("primaryLocation", ""))),
            ))
        for v in data.values():
            results.extend(_extract_workday_jobs_from_json(v, depth + 1))
    elif isinstance(data, list):
        for item in data:
            results.extend(_extract_workday_jobs_from_json(item, depth + 1))
    return results


# ---------------------------------------------------------------------------
# LinkedIn (session-cookie based — against ToS, use with caution)
# ---------------------------------------------------------------------------

def scrape_linkedin(cfg: dict) -> list[Job]:
    """
    Search LinkedIn Jobs using a session cookie.

    WARNING: This is against LinkedIn's Terms of Service.
    Use at your own risk. The li_at cookie can be revoked at any time.
    On HTTP 429 or auth redirect, this function skips gracefully.
    """
    li_cfg = cfg.get("linkedin", {})
    if not li_cfg.get("enabled", False):
        return []

    li_at = li_cfg.get("li_at_cookie", "")
    if not li_at:
        logger.warning("LinkedIn enabled but li_at_cookie is empty — skipping")
        return []

    search_criteria = cfg.get("search_criteria", {})
    titles = search_criteria.get("titles", ["Technical Program Manager"])
    location = search_criteria.get("location", "")
    max_pages = li_cfg.get("max_pages", 3)

    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/122.0.0.0 Safari/537.36"
        ),
        "Cookie": f"li_at={li_at}",
        "Referer": "https://www.linkedin.com/jobs/",
    })

    jobs = []
    query = titles[0] if titles else "Technical Program Manager"
    params = {"keywords": query, "location": location, "f_TPR": "r604800"}  # last 7 days

    for page in range(max_pages):
        params["start"] = page * 25
        url = "https://www.linkedin.com/jobs/search/?" + urlencode(params)
        try:
            resp = session.get(url, timeout=20)
        except requests.RequestException as e:
            logger.warning("LinkedIn request failed: %s", e)
            break

        if resp.status_code == 429:
            logger.warning("LinkedIn rate limited (429) — stopping LinkedIn scrape")
            break
        if resp.url and "authwall" in resp.url:
            logger.warning("LinkedIn redirected to auth wall — li_at cookie may be expired")
            break
        if resp.status_code != 200:
            logger.warning("LinkedIn returned HTTP %d — stopping", resp.status_code)
            break

        soup = BeautifulSoup(resp.text, "html.parser")
        cards = soup.select("div.base-card, li.jobs-search-results__list-item")

        if not cards:
            logger.info("LinkedIn: no job cards on page %d — stopping", page + 1)
            break

        for card in cards:
            title_el = card.select_one("h3.base-search-card__title, span.sr-only")
            company_el = card.select_one("h4.base-search-card__subtitle, a.job-card-container__company-name")
            location_el = card.select_one("span.job-search-card__location")
            link_el = card.select_one("a.base-card__full-link, a[href*='/jobs/view/']")

            title = title_el.get_text(strip=True) if title_el else ""
            company = company_el.get_text(strip=True) if company_el else ""
            location = location_el.get_text(strip=True) if location_el else ""
            href = link_el["href"].split("?")[0] if link_el else ""

            if not title or not href:
                continue

            jobs.append(Job(
                id=Job.make_id(company, title, href),
                title=title,
                company=company,
                url=href,
                description="",   # full description requires another request
                source="linkedin",
                location=location,
            ))

        logger.info("LinkedIn page %d: +%d jobs (total %d)", page + 1, len(cards), len(jobs))

        # Polite delay — randomized 8-15s as specified
        delay = random.uniform(8, 15)
        logger.debug("LinkedIn: sleeping %.1fs before next page", delay)
        time.sleep(delay)

    logger.info("LinkedIn: scraped %d jobs total", len(jobs))
    return jobs


# ---------------------------------------------------------------------------
# Google Jobs (SerpAPI or JSON-LD fallback)
# ---------------------------------------------------------------------------

def scrape_google_jobs(cfg: dict) -> list[Job]:
    """
    Search Google Jobs.
    Uses SerpAPI if serpapi_key is set; otherwise falls back to parsing JSON-LD
    from a Google search results page (fragile, may break with Google changes).
    """
    serpapi_key = cfg.get("serpapi_key", "")
    search_criteria = cfg.get("search_criteria", {})
    titles = search_criteria.get("titles", ["Senior Technical Program Manager"])
    location = search_criteria.get("location", "")

    if serpapi_key:
        return _google_jobs_via_serpapi(serpapi_key, titles, location)
    else:
        return _google_jobs_via_jsonld(titles, location)


def _google_jobs_via_serpapi(api_key: str, titles: list, location: str) -> list[Job]:
    """Use SerpAPI google_jobs engine."""
    try:
        from serpapi import GoogleSearch  # type: ignore
    except ImportError:
        try:
            # google-search-results package alternative
            import json as _json
            params = {
                "engine": "google_jobs",
                "q": titles[0] if titles else "Senior Technical Program Manager",
                "location": location,
                "api_key": api_key,
                "chips": "date_posted:week",
            }
            resp = requests.get("https://serpapi.com/search", params=params, timeout=30)
            data = resp.json()
            return _parse_serpapi_response(data, location)
        except Exception as e:
            logger.error("SerpAPI request failed: %s", e)
            return []

    params = {
        "engine": "google_jobs",
        "q": titles[0] if titles else "Senior Technical Program Manager",
        "location": location,
        "chips": "date_posted:week",
        "api_key": api_key,
    }
    try:
        search = GoogleSearch(params)
        data = search.get_dict()
        return _parse_serpapi_response(data, location)
    except Exception as e:
        logger.error("SerpAPI GoogleSearch failed: %s", e)
        return []


def _parse_serpapi_response(data: dict, location: str) -> list[Job]:
    jobs = []
    for result in data.get("jobs_results", []):
        title = result.get("title", "")
        company = result.get("company_name", "")
        job_location = result.get("location", location)
        description = result.get("description", "")
        # try to get apply link
        extensions = result.get("job_highlights", [])
        detected_ext = result.get("detected_extensions", {})
        apply_options = result.get("apply_options", [])
        url = apply_options[0].get("link", "") if apply_options else result.get("share_link", "")

        if not url:
            url = f"https://www.google.com/search?q={title}+{company}+jobs"

        jobs.append(Job(
            id=Job.make_id(company, title, url),
            title=title,
            company=company,
            url=url,
            description=description[:8000],
            source="google_jobs",
            location=job_location,
            posted_date=detected_ext.get("posted_at"),
        ))

    logger.info("Google Jobs (SerpAPI): found %d jobs", len(jobs))
    return jobs


def _google_jobs_via_jsonld(titles: list, location: str) -> list[Job]:
    """
    Fallback: parse JSON-LD blocks from Google search results.
    This is fragile and may break if Google changes their page structure.
    """
    query = (titles[0] if titles else "Senior Technical Program Manager") + " " + location
    params = {"q": query + " site:jobs.google.com OR jobs", "num": "20"}
    url = "https://www.google.com/search?" + urlencode(params)

    resp = _get(url, headers={"Accept": "text/html"})
    if not resp:
        logger.warning("Google Jobs fallback: request failed")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    jobs = []

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
            if isinstance(data, list):
                items = data
            elif isinstance(data, dict):
                items = data.get("@graph", [data])
            else:
                continue

            for item in items:
                if item.get("@type") != "JobPosting":
                    continue
                title = item.get("title", "")
                company = item.get("hiringOrganization", {}).get("name", "")
                job_loc = item.get("jobLocation", {})
                if isinstance(job_loc, list):
                    job_loc = job_loc[0] if job_loc else {}
                job_location = job_loc.get("address", {}).get("addressLocality", location)
                apply_url = item.get("url", item.get("identifier", {}).get("value", ""))
                description = BeautifulSoup(
                    item.get("description", ""), "html.parser"
                ).get_text(separator=" ", strip=True)
                posted = item.get("datePosted", "")

                if not title:
                    continue

                jobs.append(Job(
                    id=Job.make_id(company, title, apply_url),
                    title=title,
                    company=company,
                    url=apply_url,
                    description=description[:8000],
                    source="google_jobs",
                    location=job_location,
                    posted_date=posted,
                ))
        except (json.JSONDecodeError, AttributeError):
            continue

    logger.info("Google Jobs (JSON-LD fallback): found %d jobs", len(jobs))
    _sleep()
    return jobs


# ---------------------------------------------------------------------------
# Custom / generic careers page scraper
# ---------------------------------------------------------------------------

def scrape_custom(company: dict) -> list[Job]:
    """
    Generic scraper for custom career pages.
    Tries to extract job links using common patterns.
    """
    careers_url = company.get("careers_url", "")
    if not careers_url:
        return []

    resp = _get(careers_url)
    if not resp:
        logger.warning("Custom scraper: could not reach %s", careers_url)
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    jobs = []
    base = "{uri.scheme}://{uri.netloc}".format(uri=urlparse(careers_url))

    # Look for JSON-LD JobPosting
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
            for item in (data if isinstance(data, list) else [data]):
                if item.get("@type") == "JobPosting":
                    title = item.get("title", "")
                    url = item.get("url", careers_url)
                    description = BeautifulSoup(
                        item.get("description", ""), "html.parser"
                    ).get_text(separator=" ", strip=True)
                    if title:
                        jobs.append(Job(
                            id=Job.make_id(company["name"], title, url),
                            title=title,
                            company=company["name"],
                            url=url,
                            description=description[:8000],
                            source="custom",
                        ))
        except (json.JSONDecodeError, AttributeError):
            continue

    # Fall back to link scanning
    if not jobs:
        for a in soup.find_all("a", href=True):
            href = a["href"]
            text = a.get_text(strip=True)
            if not text or len(text) < 5 or len(text) > 120:
                continue
            # Heuristic: job-like links often have /job/ /career/ /opening/ in path
            if re.search(r"/(job|jobs|career|careers|opening|position|role)/", href, re.I):
                if not href.startswith("http"):
                    href = base + href if href.startswith("/") else careers_url + "/" + href
                jobs.append(Job(
                    id=Job.make_id(company["name"], text, href),
                    title=text,
                    company=company["name"],
                    url=href,
                    description="",
                    source="custom",
                ))

    logger.info("Custom %s: found %d jobs", company["name"], len(jobs))
    _sleep()
    return jobs


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def discover_all_jobs(cfg: dict) -> list[Job]:
    """
    Run all configured scrapers. Returns deduplicated list of Job objects.
    """
    all_jobs: list[Job] = []
    seen_ids: set[str] = set()

    def add_jobs(new_jobs: list[Job], source_label: str) -> None:
        added = 0
        for j in new_jobs:
            if j.id not in seen_ids:
                seen_ids.add(j.id)
                all_jobs.append(j)
                added += 1
        logger.info("%s: +%d unique jobs (deduped)", source_label, added)

    # Per-company scrapers
    for company in cfg.get("companies", []):
        ctype = company.get("type", "").lower()
        cname = company.get("name", "unknown")
        try:
            if ctype == "greenhouse":
                add_jobs(scrape_greenhouse(company), f"Greenhouse/{cname}")
            elif ctype == "lever":
                add_jobs(scrape_lever(company), f"Lever/{cname}")
            elif ctype == "workday":
                add_jobs(scrape_workday(company), f"Workday/{cname}")
            elif ctype == "custom":
                add_jobs(scrape_custom(company), f"Custom/{cname}")
            else:
                logger.warning("Unknown company type '%s' for %s — skipping", ctype, cname)
        except Exception as e:
            logger.error("Error scraping %s (%s): %s", cname, ctype, e, exc_info=True)

    # Platform-wide scrapers
    try:
        add_jobs(scrape_linkedin(cfg), "LinkedIn")
    except Exception as e:
        logger.error("LinkedIn scraper failed: %s", e, exc_info=True)

    try:
        add_jobs(scrape_google_jobs(cfg), "Google Jobs")
    except Exception as e:
        logger.error("Google Jobs scraper failed: %s", e, exc_info=True)

    logger.info("Total unique jobs discovered: %d", len(all_jobs))
    return all_jobs
