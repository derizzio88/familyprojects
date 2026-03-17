# Job Hunter — Project Context

## What this is
A Python automation tool that monitors 30+ company career pages for new job postings, scores them against Courtney's resume using Claude AI, tailors her resume and generates a cover letter for good matches, and emails her a daily summary.

## Owner
Courtney Haeflinger — Senior Technical Program Manager, Dallas TX.
Background: 20+ years in enterprise program management, AWS/Amazon/AT&T, security & risk governance, AI-enabled automation.

## Files
- `job_hunter.py` — main script (scraping, AI analysis, resume tailoring, email)
- `scheduler.py` — runs job_hunter.py on a daily schedule
- `config.json` — user config (API keys, email credentials, company URLs) — NOT committed to git
- `config.example.json` — safe template for config.json
- `resume_base.docx` — Courtney's base resume, used as template for tailored versions
- `seen_jobs.json` — cache of already-processed job IDs (prevents duplicates)
- `tailored_resumes/` — output folder for tailored resume + cover letter .docx files
- `job_hunter.log` — run history

## How it works
1. Scrapes each company URL in config.json for job listings
2. Filters out already-seen jobs (via seen_jobs.json)
3. Sends each new posting to Claude for match scoring (0-100) against Courtney's resume
4. Jobs scoring 65+ get a tailored summary rewrite + cover letter generated
5. Sends one daily email summary with scores, reasoning, and attachments for recommended roles

## Key decisions / context
- Match threshold is 65/100 — adjust in `analyze_job()` if too noisy or too quiet
- Uses `claude-opus-4-5` model for analysis and tailoring
- Scraper uses 4 strategies: auto (default), greenhouse, lever, workday
- Email sends via Gmail SMTP with App Password
- `--dry-run` flag skips email and file creation (good for testing)
- `--reset` flag clears seen_jobs.json to reprocess everything

## Common tasks
- **Add companies**: edit the `"companies"` array in config.json
- **Change run time**: edit `RUN_AT` in scheduler.py
- **Lower/raise match bar**: change `score >= 65` in `analyze_job()` in job_hunter.py
- **Update base resume**: replace resume_base.docx
- **Re-run everything fresh**: `python job_hunter.py --reset`

## Dependencies
```
pip install requests beautifulsoup4 python-docx anthropic schedule
```

## Known limitations
- JavaScript-heavy sites (some Workday, LinkedIn) may not scrape reliably
- Greenhouse/Lever direct board URLs work better than company career homepages
- Gmail App Password required (not regular Gmail password)
