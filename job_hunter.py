"""
job_hunter.py — Core orchestrator: scoring, tailoring, email digest.
"""

import hashlib
import json
import logging
import os
import re
import smtplib
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional

import anthropic

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Job:
    id: str
    title: str
    company: str
    url: str
    description: str
    source: str                          # greenhouse | lever | workday | linkedin | google_jobs
    location: str = ""
    posted_date: Optional[str] = None
    score: Optional[int] = None
    reasoning: Optional[str] = None
    match_details: Optional[dict] = None # {strengths, gaps, keywords_matched, title_match, domain_match}
    applied: bool = False
    apply_status: str = "not_attempted"  # not_attempted | auto_applied | manual_required | failed | skipped
    apply_error: Optional[str] = None
    tailored_resume_path: Optional[str] = None
    cover_letter_path: Optional[str] = None
    discovered_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())
    applied_at: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Job":
        valid = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**valid)

    @staticmethod
    def make_id(company: str, title: str, url: str) -> str:
        raw = f"{company.lower()}|{title.lower()}|{url.lower()}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Config + persistence
# ---------------------------------------------------------------------------

def load_config(config_path: str = "config.json") -> dict:
    """Load and validate config. Raises SystemExit on fatal errors."""
    if not os.path.exists(config_path):
        logger.critical("Config file not found: %s — copy config.example.json to get started.", config_path)
        raise SystemExit(1)

    with open(config_path) as f:
        cfg = json.load(f)

    # Fatal checks
    if not cfg.get("anthropic_api_key", "").startswith("sk-"):
        logger.critical("anthropic_api_key is missing or invalid in %s", config_path)
        raise SystemExit(1)

    # Defaults
    cfg.setdefault("match_threshold", 65)
    cfg.setdefault("output_dir", "output")
    cfg.setdefault("seen_jobs_file", "seen_jobs.json")
    cfg.setdefault("log_file", "job_hunter.log")
    cfg.setdefault("schedule", {}).setdefault("run_at", "08:00")
    cfg.setdefault("auto_apply", {}).setdefault("enabled", False)

    return cfg


def load_seen_jobs(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def save_seen_jobs(seen: dict, path: str) -> None:
    with open(path, "w") as f:
        json.dump(seen, f, indent=2)
    logger.debug("Saved %d seen jobs to %s", len(seen), path)


def mark_seen(job: Job, seen: dict) -> None:
    """Upsert a job into the seen dict (persists key fields)."""
    seen[job.id] = {
        "title": job.title,
        "company": job.company,
        "url": job.url,
        "score": job.score,
        "applied": job.applied,
        "apply_status": job.apply_status,
        "discovered_at": job.discovered_at,
        "applied_at": job.applied_at,
    }


# ---------------------------------------------------------------------------
# Pre-filter (before AI calls)
# ---------------------------------------------------------------------------

def filter_by_criteria(jobs: list[Job], criteria: dict) -> list[Job]:
    """
    Fast keyword/location pre-filter. Reduces AI calls.
    Returns jobs that pass all checks.
    """
    titles_lower = [t.lower() for t in criteria.get("titles", [])]
    keywords_lower = [k.lower() for k in criteria.get("keywords", [])]
    excluded_lower = [e.lower() for e in criteria.get("excluded_keywords", [])]
    location_filter = criteria.get("location", "").lower()
    remote_ok = criteria.get("remote_ok", True)

    kept = []
    for job in jobs:
        blob = f"{job.title} {job.description} {job.location}".lower()

        # Exclude keywords — reject immediately
        if any(exc in blob for exc in excluded_lower):
            logger.debug("Filtered out (excluded keyword): %s @ %s", job.title, job.company)
            continue

        # Must match at least one title keyword OR general keyword
        all_match_terms = titles_lower + keywords_lower
        if all_match_terms and not any(term in blob for term in all_match_terms):
            logger.debug("Filtered out (no keyword match): %s @ %s", job.title, job.company)
            continue

        # Location check (skip if remote or location matches)
        if location_filter and not remote_ok:
            if location_filter not in job.location.lower() and "remote" not in blob:
                logger.debug("Filtered out (location): %s @ %s", job.title, job.company)
                continue

        kept.append(job)

    logger.info("Pre-filter: %d/%d jobs passed", len(kept), len(jobs))
    return kept


# ---------------------------------------------------------------------------
# AI Scoring
# ---------------------------------------------------------------------------

SCORING_SYSTEM = """You are an expert technical recruiter evaluating job-candidate fit.
Score the job posting against the candidate profile using the rubric below.
Return ONLY valid JSON — no preamble, no markdown fences, no explanation outside the JSON.

Scoring rubric (total 100 points):
- title_match: 0-25 pts (does the role title match Senior/Principal/Director TPM level?)
- skill_alignment: 0-30 pts (overlap between job requirements and candidate top_skills)
- domain_relevance: 0-20 pts (security, cloud, AI/ML, enterprise program management)
- company_fit: 0-15 pts (company size/industry aligns with candidate background)
- location_comp: 0-10 pts (location viable, compensation range reasonable)

Required JSON schema:
{
  "score": <integer 0-100>,
  "reasoning": "<2-3 sentence summary>",
  "recommendation": "apply" | "consider" | "skip",
  "match_details": {
    "title_match": <0-25>,
    "skill_alignment": <0-30>,
    "domain_relevance": <0-20>,
    "company_fit": <0-15>,
    "location_comp": <0-10>,
    "strengths": ["<str>", ...],
    "gaps": ["<str>", ...],
    "keywords_matched": ["<str>", ...]
  }
}"""


def _extract_json(text: str) -> dict:
    """Try json.loads first; fall back to regex extraction of first {...} block."""
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass
    raise ValueError(f"Could not parse JSON from response: {text[:200]}")


def score_job_with_claude(job: Job, profile: dict, client: anthropic.Anthropic) -> Job:
    """Call Claude to score job fit. Returns updated Job with score/reasoning."""
    prompt = f"""Candidate profile:
Name: Courtney Haeflinger
Summary: {profile.get('summary', '')}
Top skills: {', '.join(profile.get('top_skills', []))}
Target level: {profile.get('target_level', 'Senior / Principal')}
Target compensation: ${profile.get('target_compensation', 'not specified')}

Job posting:
Title: {job.title}
Company: {job.company}
Location: {job.location}
URL: {job.url}
Description:
{job.description[:4000]}
"""

    for attempt in range(2):
        try:
            response = client.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=1024,
                temperature=0,
                system=SCORING_SYSTEM,
                messages=[{"role": "user", "content": prompt}],
            )
            raw = response.content[0].text
            parsed = _extract_json(raw)

            job.score = int(parsed.get("score", 0))
            job.reasoning = parsed.get("reasoning", "")
            job.match_details = parsed.get("match_details", {})
            logger.info("Scored %s @ %s: %d/100", job.title, job.company, job.score)
            return job

        except anthropic.APIError as e:
            if attempt == 0:
                logger.warning("Claude API error (will retry in 30s): %s", e)
                time.sleep(30)
            else:
                logger.error("Claude API error after retry: %s", e)
                job.score = None
                return job
        except ValueError as e:
            logger.error("JSON parse failure for %s @ %s: %s", job.title, job.company, e)
            job.score = None
            return job

    return job


# ---------------------------------------------------------------------------
# Resume tailoring
# ---------------------------------------------------------------------------

TAILORING_SYSTEM = """You are an expert resume writer helping a Senior Technical Program Manager tailor her resume.
Given the job description and candidate profile, produce tailored content.
Return ONLY valid JSON — no preamble, no markdown fences.

Required JSON schema:
{
  "tailored_bullets": [
    "<action verb> + <specific achievement with quantification>",
    ...
  ],
  "reordered_skills": ["<skill>", ...],
  "cover_letter": "<3 paragraphs separated by \\n\\n, <=250 words total>"
}

Rules:
- tailored_bullets: 5-7 bullets, each starting with a strong action verb, quantified where possible
- reordered_skills: candidate's skills reordered to put most relevant to this job first (use existing skills only, do not invent new ones)
- cover_letter: paragraph 1 = why this company/role excites her, paragraph 2 = top 2-3 relevant achievements, paragraph 3 = call to action"""


def tailor_resume(job: Job, profile: dict, client: anthropic.Anthropic) -> Optional[dict]:
    """Call Claude to produce tailored resume content. Returns dict or None on failure."""
    prompt = f"""Candidate profile:
Summary: {profile.get('summary', '')}
Top skills: {', '.join(profile.get('top_skills', []))}

Job posting:
Title: {job.title}
Company: {job.company}
Description:
{job.description[:4000]}

Tailor the resume bullets and cover letter to this specific role."""

    try:
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=2048,
            temperature=0,
            system=TAILORING_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = response.content[0].text
        return _extract_json(raw)
    except Exception as e:
        logger.error("Tailoring failed for %s @ %s: %s", job.title, job.company, e)
        return None


def _safe_filename(s: str) -> str:
    return re.sub(r"[^\w\-]", "_", s)[:40]


def build_resume_docx(job: Job, tailored: dict, base_resume_path: str, output_dir: str) -> Optional[str]:
    """Inject tailored content into base resume and save. Returns path or None."""
    try:
        from docx import Document
        from docx.shared import Pt

        doc = Document(base_resume_path)

        # Append tailored section at end
        doc.add_heading("Tailored Highlights — " + job.title, level=2)
        doc.add_paragraph(f"Role: {job.title} at {job.company}")

        bullets = tailored.get("tailored_bullets", [])
        if bullets:
            doc.add_heading("Key Achievements (Tailored)", level=3)
            for bullet in bullets:
                p = doc.add_paragraph(style="List Bullet")
                p.add_run(bullet)

        skills = tailored.get("reordered_skills", [])
        if skills:
            doc.add_heading("Core Competencies (Reordered)", level=3)
            doc.add_paragraph(" • ".join(skills))

        folder = _make_output_folder(job, output_dir)
        path = os.path.join(folder, "tailored_resume.docx")
        doc.save(path)
        logger.info("Saved tailored resume: %s", path)
        return path

    except Exception as e:
        logger.error("build_resume_docx failed for %s @ %s: %s", job.title, job.company, e)
        return None


def build_cover_letter_docx(job: Job, tailored: dict, output_dir: str) -> Optional[str]:
    """Create cover letter .docx. Returns path or None."""
    try:
        from docx import Document
        from docx.shared import Inches, Pt
        from docx.enum.text import WD_ALIGN_PARAGRAPH

        cover_text = tailored.get("cover_letter", "")
        if not cover_text:
            return None

        doc = Document()
        # Header
        doc.add_paragraph(datetime.now().strftime("%B %d, %Y"))
        doc.add_paragraph()
        doc.add_paragraph(f"Re: {job.title} — {job.company}")
        doc.add_paragraph()

        for para in cover_text.split("\n\n"):
            p = doc.add_paragraph(para.strip())
            p.paragraph_format.space_after = Pt(12)

        doc.add_paragraph()
        doc.add_paragraph("Sincerely,")
        doc.add_paragraph()
        doc.add_paragraph("Courtney Haeflinger")

        folder = _make_output_folder(job, output_dir)
        path = os.path.join(folder, "cover_letter.docx")
        doc.save(path)
        logger.info("Saved cover letter: %s", path)
        return path

    except Exception as e:
        logger.error("build_cover_letter_docx failed for %s @ %s: %s", job.title, job.company, e)
        return None


def _make_output_folder(job: Job, output_dir: str) -> str:
    date_str = datetime.now().strftime("%Y%m%d")
    name = f"{_safe_filename(job.company)}_{_safe_filename(job.title)}_{date_str}"
    folder = os.path.join(output_dir, name)
    os.makedirs(folder, exist_ok=True)
    return folder


# ---------------------------------------------------------------------------
# Email digest
# ---------------------------------------------------------------------------

def build_digest_html(
    new_jobs: list[Job],
    threshold: int,
    run_date: str,
    dry_run: bool = False,
) -> str:
    """Build HTML email body."""

    above = [j for j in new_jobs if j.score is not None and j.score >= threshold]
    below = [j for j in new_jobs if j.score is not None and j.score < threshold]
    unscored = [j for j in new_jobs if j.score is None]

    above.sort(key=lambda j: j.score or 0, reverse=True)

    def score_color(s: int) -> str:
        if s >= 80:
            return "#1a7a1a"
        if s >= 65:
            return "#5a7a00"
        if s >= 50:
            return "#8a6000"
        return "#8a0000"

    def apply_badge(j: Job) -> str:
        colors = {
            "auto_applied": "#1a7a1a",
            "manual_required": "#e07000",
            "failed": "#aa0000",
            "skipped": "#666666",
            "not_attempted": "#888888",
        }
        c = colors.get(j.apply_status, "#888888")
        return f'<span style="background:{c};color:white;padding:2px 8px;border-radius:3px;font-size:11px">{j.apply_status.replace("_"," ")}</span>'

    rows_above = ""
    for j in above:
        md = j.match_details or {}
        strengths = "<br>".join(f"✓ {s}" for s in md.get("strengths", []))
        gaps = "<br>".join(f"✗ {g}" for g in md.get("gaps", []))
        kw = ", ".join(md.get("keywords_matched", []))
        rows_above += f"""
<tr style="border-bottom:1px solid #eee">
  <td style="padding:12px 8px">
    <a href="{j.url}" style="font-weight:bold;color:#1a4080;font-size:15px">{j.title}</a><br>
    <span style="color:#444">{j.company}</span>
    {f'<span style="color:#888;font-size:12px"> · {j.location}</span>' if j.location else ''}
  </td>
  <td style="padding:12px 8px;text-align:center">
    <span style="font-size:24px;font-weight:bold;color:{score_color(j.score)}">{j.score}</span>
  </td>
  <td style="padding:12px 8px;font-size:13px;color:#333">{j.reasoning or ''}</td>
  <td style="padding:12px 8px;font-size:12px">
    {f'<b>Strengths:</b><br>{strengths}' if strengths else ''}
    {f'<br><b>Gaps:</b><br>{gaps}' if gaps else ''}
    {f'<br><b>Keywords:</b> {kw}' if kw else ''}
  </td>
  <td style="padding:12px 8px;text-align:center">{apply_badge(j)}</td>
</tr>"""

    rows_below = ""
    for j in below:
        rows_below += f"""
<tr style="border-bottom:1px solid #f5f5f5">
  <td style="padding:8px"><a href="{j.url}" style="color:#555">{j.title}</a> — {j.company}</td>
  <td style="padding:8px;text-align:center;color:{score_color(j.score)}">{j.score}</td>
  <td style="padding:8px;font-size:12px;color:#666">{j.reasoning or ''}</td>
</tr>"""

    unscored_list = "".join(
        f'<li><a href="{j.url}">{j.title} — {j.company}</a> (scoring failed)</li>'
        for j in unscored
    )

    dry_run_banner = (
        '<div style="background:#fff3cd;border:1px solid #ffc107;padding:10px;margin-bottom:20px;border-radius:4px">'
        '<strong>DRY RUN</strong> — No email was actually sent during this run. No files were written.</div>'
        if dry_run else ""
    )

    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><style>
  body {{ font-family: -apple-system, Arial, sans-serif; color: #222; max-width: 900px; margin: 0 auto; padding: 20px; }}
  table {{ border-collapse: collapse; width: 100%; }}
  th {{ background: #f0f4ff; text-align: left; padding: 10px 8px; }}
  h2 {{ color: #1a4080; border-bottom: 2px solid #1a4080; padding-bottom: 6px; }}
  h3 {{ color: #444; }}
</style></head>
<body>
{dry_run_banner}
<h1 style="color:#1a4080">Job Hunter Daily Digest</h1>
<p style="color:#666">{run_date} · {len(new_jobs)} new jobs discovered · {len(above)} match threshold ({threshold}+)</p>

<h2>Recommended Roles ({len(above)})</h2>
{"<p style='color:#888'>No jobs above threshold today.</p>" if not above else
f'''<table>
<tr>
  <th style="width:25%">Role</th>
  <th style="width:8%">Score</th>
  <th style="width:28%">AI Reasoning</th>
  <th style="width:28%">Details</th>
  <th style="width:11%">Apply Status</th>
</tr>
{rows_above}
</table>'''}

{"" if not below else f'''
<h2>Other Jobs Reviewed ({len(below)})</h2>
<table>
<tr><th>Role</th><th>Score</th><th>Reasoning</th></tr>
{rows_below}
</table>
'''}

{"" if not unscored else f'<h3>Could Not Score ({len(unscored)})</h3><ul>{unscored_list}</ul>'}

<hr style="border:none;border-top:1px solid #ddd;margin-top:30px">
<p style="color:#aaa;font-size:12px">Generated by Job Hunter · Courtney Haeflinger</p>
</body>
</html>"""


def send_daily_digest(
    new_jobs: list[Job],
    cfg: dict,
    run_date: str,
    dry_run: bool = False,
) -> None:
    """Build and send (or log) the daily digest email."""
    threshold = cfg.get("match_threshold", 65)
    above = [j for j in new_jobs if j.score is not None and j.score >= threshold]
    html = build_digest_html(new_jobs, threshold, run_date, dry_run=dry_run)

    subject = f"Job Hunter Digest — {run_date} — {len(above)} recommended"

    if dry_run:
        logger.info("[DRY RUN] Would send digest: %s (%d new jobs)", subject, len(new_jobs))
        return

    email_cfg = cfg.get("email", {})
    if not email_cfg.get("from_address") or not email_cfg.get("app_password"):
        logger.error("Email config incomplete — skipping digest send")
        return

    msg = MIMEMultipart("mixed")
    msg["From"] = email_cfg["from_address"]
    msg["To"] = email_cfg["to_address"]
    msg["Subject"] = subject

    msg.attach(MIMEText(html, "html"))

    # Attach .docx files for above-threshold jobs
    for job in above:
        for path_attr in ("tailored_resume_path", "cover_letter_path"):
            fpath = getattr(job, path_attr, None)
            if fpath and os.path.exists(fpath):
                with open(fpath, "rb") as f:
                    part = MIMEApplication(f.read(), Name=os.path.basename(fpath))
                part["Content-Disposition"] = f'attachment; filename="{os.path.basename(fpath)}"'
                msg.attach(part)

    try:
        with smtplib.SMTP(email_cfg["smtp_host"], email_cfg.get("smtp_port", 587)) as server:
            server.starttls()
            server.login(email_cfg["from_address"], email_cfg["app_password"])
            server.sendmail(
                email_cfg["from_address"],
                email_cfg["to_address"],
                msg.as_string(),
            )
        logger.info("Digest email sent to %s (%d new jobs)", email_cfg["to_address"], len(new_jobs))
    except Exception as e:
        logger.error("Failed to send digest email: %s", e)


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def run_pipeline(cfg: dict, dry_run: bool = False, score_only: bool = False) -> None:
    """
    Full pipeline: discover → filter → deduplicate → score → tailor → apply → email.
    """
    from job_searcher import discover_all_jobs
    from auto_apply import apply_to_job

    run_date = datetime.now().strftime("%Y-%m-%d %H:%M")
    seen_path = cfg.get("seen_jobs_file", "seen_jobs.json")
    output_dir = cfg.get("output_dir", "output")
    threshold = cfg.get("match_threshold", 65)
    base_resume = "resume_base.docx"

    os.makedirs(output_dir, exist_ok=True)

    seen = load_seen_jobs(seen_path)
    logger.info("Loaded %d seen jobs from %s", len(seen), seen_path)

    # 1. Discover
    logger.info("=== DISCOVER ===")
    all_jobs = discover_all_jobs(cfg)
    logger.info("Discovered %d total job listings", len(all_jobs))

    # 2. Pre-filter
    criteria = cfg.get("search_criteria", {})
    filtered = filter_by_criteria(all_jobs, criteria)

    # 3. Deduplicate
    new_jobs = [j for j in filtered if j.id not in seen]
    logger.info("%d new jobs after deduplication (skipped %d already seen)",
                len(new_jobs), len(filtered) - len(new_jobs))

    if not new_jobs:
        logger.info("No new jobs to process — sending empty digest")
        if not score_only:
            send_daily_digest([], cfg, run_date, dry_run=dry_run)
        return

    # 4. Score
    logger.info("=== SCORE (%d jobs) ===", len(new_jobs))
    client = anthropic.Anthropic(api_key=cfg["anthropic_api_key"])
    profile = cfg.get("profile", {})

    for i, job in enumerate(new_jobs):
        logger.info("Scoring %d/%d: %s @ %s", i + 1, len(new_jobs), job.title, job.company)
        job = score_job_with_claude(job, profile, client)
        mark_seen(job, seen)
        if not dry_run:
            save_seen_jobs(seen, seen_path)

    if score_only:
        logger.info("=== SCORE ONLY mode — stopping before tailor/apply/email ===")
        for j in new_jobs:
            logger.info("  [%3s] %s @ %s", j.score or "?", j.title, j.company)
        return

    # 5. Tailor
    above_threshold = [j for j in new_jobs if j.score is not None and j.score >= threshold]
    logger.info("=== TAILOR (%d jobs >= %d) ===", len(above_threshold), threshold)

    has_base_resume = os.path.exists(base_resume)
    if not has_base_resume:
        logger.warning("resume_base.docx not found — skipping docx generation")

    for job in above_threshold:
        logger.info("Tailoring: %s @ %s (score=%d)", job.title, job.company, job.score)
        tailored = tailor_resume(job, profile, client)
        if tailored and not dry_run:
            if has_base_resume:
                job.tailored_resume_path = build_resume_docx(job, tailored, base_resume, output_dir)
            job.cover_letter_path = build_cover_letter_docx(job, tailored, output_dir)
        mark_seen(job, seen)
        if not dry_run:
            save_seen_jobs(seen, seen_path)

    # 6. Auto-apply
    auto_apply_cfg = cfg.get("auto_apply", {})
    if auto_apply_cfg.get("enabled") and not dry_run:
        logger.info("=== AUTO-APPLY ===")
        enabled_platforms = set(auto_apply_cfg.get("platforms", []))

        for job in above_threshold:
            if job.source not in enabled_platforms:
                job.apply_status = "skipped"
                logger.info("Skipping auto-apply (platform %s not enabled): %s @ %s",
                            job.source, job.title, job.company)
                continue

            logger.info("Auto-applying: %s @ %s via %s", job.title, job.company, job.source)
            job = apply_to_job(job, auto_apply_cfg.get("form_answers", {}))
            mark_seen(job, seen)
            save_seen_jobs(seen, seen_path)
    else:
        if dry_run:
            logger.info("[DRY RUN] Skipping auto-apply")
        elif not auto_apply_cfg.get("enabled"):
            logger.info("Auto-apply disabled in config")

    # 7. Email digest
    logger.info("=== EMAIL DIGEST ===")
    send_daily_digest(new_jobs, cfg, run_date, dry_run=dry_run)

    # Final summary
    applied = [j for j in new_jobs if j.apply_status == "auto_applied"]
    manual = [j for j in new_jobs if j.apply_status == "manual_required"]
    logger.info(
        "=== DONE === discovered=%d filtered=%d new=%d above_threshold=%d "
        "auto_applied=%d manual_required=%d",
        len(all_jobs), len(filtered), len(new_jobs),
        len(above_threshold), len(applied), len(manual),
    )
