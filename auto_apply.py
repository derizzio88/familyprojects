"""
auto_apply.py — Playwright-based form automation for job applications.

Supported platforms: Greenhouse (~90%), Lever (~85%), LinkedIn Easy Apply (~85%), Workday (~35%)

NOTE: Playwright must be installed: pip install playwright && playwright install chromium
"""

import logging
import os
import re
from datetime import datetime
from typing import Optional

from job_hunter import Job

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _screenshot_path(job: Job, label: str) -> str:
    """Generate a screenshot path for failed/captcha states."""
    safe_company = re.sub(r"[^\w]", "_", job.company)[:20]
    safe_title = re.sub(r"[^\w]", "_", job.title)[:20]
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    folder = os.path.join("output", "screenshots")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, f"{safe_company}_{safe_title}_{label}_{ts}.png")


def _mark_manual(job: Job, reason: str, screenshot: Optional[str] = None) -> Job:
    job.apply_status = "manual_required"
    job.apply_error = reason
    if screenshot:
        job.apply_error += f" | screenshot: {screenshot}"
    logger.warning("Manual required for %s @ %s: %s", job.title, job.company, reason)
    return job


def _mark_failed(job: Job, error: str, screenshot: Optional[str] = None) -> Job:
    job.apply_status = "failed"
    job.apply_error = error
    if screenshot:
        job.apply_error += f" | screenshot: {screenshot}"
    logger.error("Auto-apply FAILED for %s @ %s: %s", job.title, job.company, error)
    return job


def _fill_field(page, selector: str, value: str, timeout: int = 5000) -> bool:
    """Try to fill a form field. Returns True on success."""
    try:
        el = page.locator(selector).first
        el.wait_for(timeout=timeout, state="visible")
        el.fill(value)
        return True
    except Exception:
        return False


def _fill_field_by_label(page, label_text: str, value: str) -> bool:
    """Find input by its label text and fill it."""
    try:
        page.get_by_label(re.compile(label_text, re.I)).first.fill(value)
        return True
    except Exception:
        return False


def _select_by_label(page, label_text: str, value: str) -> bool:
    """Select an option in a <select> by label text."""
    try:
        page.get_by_label(re.compile(label_text, re.I)).first.select_option(label=value)
        return True
    except Exception:
        return False


def _upload_file(page, selector: str, filepath: str, timeout: int = 5000) -> bool:
    """Upload a file to an <input type=file>."""
    if not filepath or not os.path.exists(filepath):
        return False
    try:
        page.locator(selector).first.set_input_files(filepath)
        return True
    except Exception:
        return False


def _cover_letter_text(job: Job) -> str:
    """Read cover letter .docx as plain text for pasting into forms."""
    if not job.cover_letter_path or not os.path.exists(job.cover_letter_path):
        return ""
    try:
        from docx import Document
        doc = Document(job.cover_letter_path)
        return "\n\n".join(p.text for p in doc.paragraphs if p.text.strip())
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Greenhouse auto-apply
# ---------------------------------------------------------------------------

def apply_greenhouse(job: Job, answers: dict, page) -> Job:
    """
    Fill Greenhouse application form.
    Greenhouse forms are fairly consistent: standard fields + EEO at the end.
    """
    try:
        page.goto(job.url, timeout=30000, wait_until="networkidle")

        # Detect CAPTCHA before filling
        if page.locator("iframe[src*='recaptcha'], div.g-recaptcha").count() > 0:
            ss = _screenshot_path(job, "captcha")
            page.screenshot(path=ss)
            return _mark_manual(job, "CAPTCHA detected on Greenhouse form", ss)

        # Basic fields
        _fill_field_by_label(page, r"first.?name", answers.get("first_name", ""))
        _fill_field_by_label(page, r"last.?name", answers.get("last_name", ""))
        _fill_field_by_label(page, r"email", answers.get("email", ""))
        _fill_field_by_label(page, r"phone", answers.get("phone", ""))
        _fill_field_by_label(page, r"linkedin", answers.get("linkedin_url", ""))
        _fill_field_by_label(page, r"location|city", answers.get("location_city", ""))

        # Resume upload
        resume_path = job.tailored_resume_path or "resume_base.docx"
        _upload_file(page, "input[type=file][name*='resume'], input[type=file][id*='resume']", resume_path)

        # Cover letter — try upload first, then text field
        cl_text = _cover_letter_text(job)
        if job.cover_letter_path and os.path.exists(job.cover_letter_path):
            _upload_file(page, "input[type=file][name*='cover'], input[type=file][id*='cover']",
                         job.cover_letter_path)
        if cl_text:
            _fill_field(page, "textarea[name*='cover'], textarea[id*='cover']", cl_text)

        # Work authorization
        work_auth = answers.get("work_authorization", "Yes")
        try:
            page.get_by_label(re.compile(r"authorized|work auth|eligible", re.I)).first.select_option(
                label=work_auth
            )
        except Exception:
            pass

        # Sponsorship
        sponsorship = answers.get("requires_sponsorship", "No")
        try:
            page.get_by_label(re.compile(r"sponsorship|visa", re.I)).first.select_option(
                label=sponsorship
            )
        except Exception:
            pass

        # EEO fields
        _select_by_label(page, r"gender", answers.get("eeo_gender", ""))
        _select_by_label(page, r"race|ethnicity", answers.get("eeo_race", ""))
        _select_by_label(page, r"veteran", answers.get("eeo_veteran", "No"))
        _select_by_label(page, r"disabilit", answers.get("eeo_disability", "No"))

        # Screenshot before submit for audit
        ss_before = _screenshot_path(job, "before_submit")
        page.screenshot(path=ss_before)

        # Submit
        submit_btn = page.get_by_role("button", name=re.compile(r"submit|apply", re.I)).first
        submit_btn.click(timeout=10000)
        page.wait_for_load_state("networkidle", timeout=20000)

        # Verify success — look for confirmation text
        page_text = page.content().lower()
        success_signals = ["thank you", "application received", "successfully submitted",
                           "we'll be in touch", "confirmation"]
        if any(sig in page_text for sig in success_signals):
            job.applied = True
            job.apply_status = "auto_applied"
            job.applied_at = datetime.utcnow().isoformat()
            logger.info("AUTO-APPLIED (Greenhouse): %s @ %s", job.title, job.company)
        else:
            ss = _screenshot_path(job, "post_submit")
            page.screenshot(path=ss)
            return _mark_manual(job, "Submit completed but no success confirmation found", ss)

    except Exception as e:
        ss = _screenshot_path(job, "error")
        try:
            page.screenshot(path=ss)
        except Exception:
            ss = None
        return _mark_failed(job, f"Greenhouse apply error: {e}", ss)

    return job


# ---------------------------------------------------------------------------
# Lever auto-apply
# ---------------------------------------------------------------------------

def apply_lever(job: Job, answers: dict, page) -> Job:
    """
    Fill Lever application form.
    Lever forms use a consistent structure with full-name, email, phone fields.
    """
    try:
        page.goto(job.url, timeout=30000, wait_until="networkidle")

        # Lever "Apply" button may need clicking first
        apply_btn = page.get_by_role("link", name=re.compile(r"apply", re.I)).first
        try:
            apply_btn.click(timeout=5000)
            page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            pass  # May already be on apply page

        if page.locator("iframe[src*='recaptcha'], div.g-recaptcha").count() > 0:
            ss = _screenshot_path(job, "captcha")
            page.screenshot(path=ss)
            return _mark_manual(job, "CAPTCHA detected on Lever form", ss)

        # Lever uses full name as one field
        full_name = f"{answers.get('first_name', '')} {answers.get('last_name', '')}".strip()
        _fill_field_by_label(page, r"full.?name|name", full_name)
        _fill_field_by_label(page, r"email", answers.get("email", ""))
        _fill_field_by_label(page, r"phone", answers.get("phone", ""))
        _fill_field_by_label(page, r"linkedin|profile", answers.get("linkedin_url", ""))
        _fill_field_by_label(page, r"github", answers.get("github_url", ""))
        _fill_field_by_label(page, r"portfolio|website", answers.get("portfolio_url", ""))
        _fill_field_by_label(page, r"location|city", answers.get("location_city", ""))

        # Resume upload
        resume_path = job.tailored_resume_path or "resume_base.docx"
        _upload_file(page, "input[type=file]", resume_path)

        # Cover letter text field (Lever typically uses a textarea)
        cl_text = _cover_letter_text(job)
        if cl_text:
            try:
                cl_area = page.locator("textarea").filter(
                    has_text=""
                ).or_(page.get_by_placeholder(re.compile(r"cover letter|message", re.I))).first
                cl_area.fill(cl_text)
            except Exception:
                pass

        # Additional questions — check for salary/compensation fields
        _fill_field_by_label(page, r"salary|compensation|desired", answers.get("salary_expectation", ""))
        _fill_field_by_label(page, r"years.{0,15}experience", answers.get("years_experience", ""))

        ss_before = _screenshot_path(job, "before_submit")
        page.screenshot(path=ss_before)

        submit_btn = page.get_by_role("button", name=re.compile(r"submit|apply|send", re.I)).first
        submit_btn.click(timeout=10000)
        page.wait_for_load_state("networkidle", timeout=20000)

        page_text = page.content().lower()
        success_signals = ["thank you", "application received", "successfully",
                           "we'll review", "confirmation", "applied"]
        if any(sig in page_text for sig in success_signals):
            job.applied = True
            job.apply_status = "auto_applied"
            job.applied_at = datetime.utcnow().isoformat()
            logger.info("AUTO-APPLIED (Lever): %s @ %s", job.title, job.company)
        else:
            ss = _screenshot_path(job, "post_submit")
            page.screenshot(path=ss)
            return _mark_manual(job, "Submit completed but no success confirmation found", ss)

    except Exception as e:
        ss = _screenshot_path(job, "error")
        try:
            page.screenshot(path=ss)
        except Exception:
            ss = None
        return _mark_failed(job, f"Lever apply error: {e}", ss)

    return job


# ---------------------------------------------------------------------------
# LinkedIn Easy Apply
# ---------------------------------------------------------------------------

def apply_linkedin(job: Job, answers: dict, page) -> Job:
    """
    LinkedIn Easy Apply wizard automation.
    Multi-step modals with custom questions → manual_required.
    """
    try:
        page.goto(job.url, timeout=30000, wait_until="networkidle")

        # Find and click Easy Apply button
        easy_apply_btn = page.get_by_role("button", name=re.compile(r"easy apply", re.I)).first
        try:
            easy_apply_btn.wait_for(timeout=8000, state="visible")
            easy_apply_btn.click()
        except Exception:
            return _mark_manual(job, "LinkedIn Easy Apply button not found — may require full application")

        page.wait_for_selector("div.jobs-easy-apply-modal, div[data-test-modal]", timeout=10000)

        # Step counter — LinkedIn Easy Apply can have multiple pages
        max_steps = 10
        for step in range(max_steps):
            # Contact info step
            _fill_field_by_label(page, r"first.?name", answers.get("first_name", ""))
            _fill_field_by_label(page, r"last.?name", answers.get("last_name", ""))
            _fill_field_by_label(page, r"email", answers.get("email", ""))
            _fill_field_by_label(page, r"phone", answers.get("phone", ""))
            _fill_field_by_label(page, r"city|location", answers.get("location_city", ""))

            # Resume — LinkedIn stores previously uploaded resumes; may auto-select
            resume_input = page.locator("input[type=file][name*='resume']").first
            if resume_input.count() > 0:
                resume_path = job.tailored_resume_path or "resume_base.docx"
                if resume_path and os.path.exists(resume_path):
                    _upload_file(page, "input[type=file][name*='resume']", resume_path)

            # Work authorization
            try:
                page.get_by_label(re.compile(r"authorized|work auth", re.I)).first.select_option(
                    label=answers.get("work_authorization", "Yes")
                )
            except Exception:
                pass

            # Check for custom questions (text areas, radio groups beyond standard)
            custom_textareas = page.locator("textarea").count()
            custom_radios = page.locator("fieldset").count()
            if custom_textareas > 0 or custom_radios > 2:
                ss = _screenshot_path(job, f"custom_questions_step{step}")
                page.screenshot(path=ss)
                return _mark_manual(
                    job,
                    f"LinkedIn step {step+1} has custom questions requiring manual answers",
                    ss,
                )

            # Try "Next" or "Review" or "Submit application"
            next_btn = page.get_by_role("button", name=re.compile(r"next|continue|review", re.I)).first
            submit_btn = page.get_by_role(
                "button", name=re.compile(r"submit application|apply now", re.I)
            ).first

            try:
                submit_btn.wait_for(timeout=1000, state="visible")
                # Final submit step
                ss_before = _screenshot_path(job, "before_submit")
                page.screenshot(path=ss_before)
                submit_btn.click(timeout=10000)
                page.wait_for_load_state("networkidle", timeout=20000)

                page_text = page.content().lower()
                if any(sig in page_text for sig in ["application sent", "applied", "thank you"]):
                    job.applied = True
                    job.apply_status = "auto_applied"
                    job.applied_at = datetime.utcnow().isoformat()
                    logger.info("AUTO-APPLIED (LinkedIn): %s @ %s", job.title, job.company)
                else:
                    ss = _screenshot_path(job, "post_submit")
                    page.screenshot(path=ss)
                    return _mark_manual(job, "LinkedIn submit — no success confirmation", ss)
                break

            except Exception:
                # Not on final submit yet — click next
                try:
                    next_btn.click(timeout=5000)
                    page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    ss = _screenshot_path(job, f"stuck_step{step}")
                    page.screenshot(path=ss)
                    return _mark_manual(job, f"Stuck on LinkedIn step {step+1}", ss)
        else:
            ss = _screenshot_path(job, "max_steps")
            page.screenshot(path=ss)
            return _mark_manual(job, f"LinkedIn: exceeded {max_steps} wizard steps", ss)

    except Exception as e:
        ss = _screenshot_path(job, "error")
        try:
            page.screenshot(path=ss)
        except Exception:
            ss = None
        return _mark_failed(job, f"LinkedIn apply error: {e}", ss)

    return job


# ---------------------------------------------------------------------------
# Workday auto-apply (best-effort, always manual_required)
# ---------------------------------------------------------------------------

def apply_workday(job: Job, answers: dict, page) -> Job:
    """
    Workday is account-gated and highly variable.
    Best effort: navigate to apply page, upload resume + contact info.
    Always returns manual_required.
    """
    try:
        page.goto(job.url, timeout=30000, wait_until="networkidle")

        # Try to find an "Apply" button
        apply_btn = page.get_by_role("button", name=re.compile(r"apply", re.I)).first
        try:
            apply_btn.wait_for(timeout=5000, state="visible")
            apply_btn.click()
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass

        # Fill what we can
        _fill_field_by_label(page, r"first.?name", answers.get("first_name", ""))
        _fill_field_by_label(page, r"last.?name", answers.get("last_name", ""))
        _fill_field_by_label(page, r"email", answers.get("email", ""))
        _fill_field_by_label(page, r"phone", answers.get("phone", ""))

        # Try resume upload
        resume_path = job.tailored_resume_path or "resume_base.docx"
        _upload_file(page, "input[type=file]", resume_path)

    except Exception as e:
        logger.warning("Workday best-effort fill error for %s @ %s: %s",
                       job.title, job.company, e)

    finally:
        ss = _screenshot_path(job, "workday_state")
        try:
            page.screenshot(path=ss)
        except Exception:
            ss = None
        return _mark_manual(job, "Workday is account-gated — manual completion required", ss)


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

def apply_to_job(job: Job, form_answers: dict) -> Job:
    """
    Main entry point: launch Playwright and dispatch to the correct platform handler.
    headless=False for visibility during apply.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.error("Playwright not installed. Run: pip install playwright && playwright install chromium")
        return _mark_failed(job, "Playwright not installed")

    platform = job.source.lower()
    handler_map = {
        "greenhouse": apply_greenhouse,
        "lever": apply_lever,
        "linkedin": apply_linkedin,
        "workday": apply_workday,
    }

    handler = handler_map.get(platform)
    if not handler:
        job.apply_status = "skipped"
        job.apply_error = f"No auto-apply handler for platform: {platform}"
        logger.info("No handler for platform '%s' — skipping %s @ %s", platform, job.title, job.company)
        return job

    logger.info("Starting auto-apply for %s @ %s (platform=%s)", job.title, job.company, platform)

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = browser.new_context(
                viewport={"width": 1280, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/122.0.0.0 Safari/537.36"
                ),
                locale="en-US",
            )

            # Inject LinkedIn cookie if available and applying to LinkedIn
            if platform == "linkedin" and form_answers.get("_li_at_cookie"):
                context.add_cookies([{
                    "name": "li_at",
                    "value": form_answers["_li_at_cookie"],
                    "domain": ".linkedin.com",
                    "path": "/",
                }])

            page = context.new_page()

            try:
                job = handler(job, form_answers, page)
            finally:
                context.close()
                browser.close()

    except Exception as e:
        return _mark_failed(job, f"Playwright launch error: {e}")

    return job
