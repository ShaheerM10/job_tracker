# JobTrack — Django Job Application Tracker

## Setup

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Set environment variables (create a .env file)
GOOGLE_CLIENT_ID=your-google-oauth-client-id
GOOGLE_CLIENT_SECRET=your-google-oauth-client-secret
SECRET_KEY=your-django-secret-key
DATABASE_URL=sqlite:///db.sqlite3
JSEARCH_API_KEY=your-jsearch-key   # for Find Jobs, from app.openwebninja.com
LOGO_DEV_KEY=pk_your-key           # for company logos, from logo.dev
LOGO_DEV_SECRET_KEY=sk_your-key    # keeps copies of them; the free plan has enough for about 250 companies a month
GROQ_API_KEY=your-groq-key         # for Autofill and AI resume checks, from console.groq.com

# 3. Run migrations
python manage.py migrate

# 4. Create superuser (optional, for admin access)
python manage.py createsuperuser

# 5. Start server
python manage.py runserver
```

## Google OAuth Setup

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project → Enable "Google OAuth2.0 API"
3. Create OAuth 2.0 credentials (Web Application)
4. Add authorized redirect URI: `http://localhost:8000/accounts/google/login/callback/`
5. Copy Client ID & Secret into your `.env` or `settings.py`

**Alternative without Google OAuth:**  
Users can also register with email/password at `/accounts/signup/`

## Features

- ✅ Google OAuth login + email/password auth
- ✅ Add applications: title, company, resume upload, job link, description
- ✅ 8 status stages: Applied → Accepted
- ✅ Analytics dashboard with bar chart (monthly) + donut (status)
- ✅ Filter/search applications list
- ✅ Find jobs (JSearch) with résumé match scores, company size and custom date filters
- ✅ Edit & delete applications
- ✅ Per-user data isolation

## Job collection

Find jobs collects openings from the company job pages listed in `jobs/boards.txt`, in a background process that starts by itself
(or run `python manage.py collect_jobs`). Pages are checked every 12 hours to 3 days. It follows each site's robots.txt.

- `JOB_COMPANIES=5000` collects only the first 5,000 companies. Left out, it is all of them on SQLite and 300 on a hosted database.
- `COLLECT_JOBS=False` turns it off.
- A hosted site skips Workday, which turns away hosted servers. To add those jobs, put the site's public database address in `.env`
  as `LIVE_DATABASE_URL` on a home computer and run `python manage.py collect_jobs --live` there.

The company list was built from [SimplifyJobs](https://github.com/SimplifyJobs), [storesignalhq/ats-job-boards](https://github.com/storesignalhq/ats-job-boards)
(CC BY 4.0), [7bshiup/ats-career-boards](https://github.com/7bshiup/ats-career-boards) (CC BY 4.0),
[job-board-aggregator](https://github.com/Riley-Dorrington/job-board-aggregator), [workday-jobs-api](https://github.com/Perufitlife/workday-jobs-api),
[gilmetdinov/ats-job-boards](https://github.com/gilmetdinov/ats-job-boards) and [ats-company-slugs](https://github.com/datakit457/ats-company-slugs).
Jobs that Trackr didn't collect itself are added from [Stapply's free daily file](https://data.stapply.ai) (CC0): US jobs from the
last 30 days, up to 500,000. A hosted site does this by itself; elsewhere run `python manage.py collect_jobs --file`, or set `JOB_FILE=True`.
`JOB_FILE=False` turns it off, and `JOB_FILE_DAYS` and `JOB_FILE_LIMIT` change how much is kept. Descriptions belong to the employers and
aren't covered by CC0: set `JOB_FILE_TEXT=False` before opening the site to the public, and only the skills and experience they ask for are kept.

About half the company list came only from job-board-aggregator, whose data is CC BY-NC 4.0, so remove those before any commercial use.

Town names are from [GeoNames](https://www.geonames.org) (CC BY 4.0).

## Email tracking

Account menu > Email tracking connects Gmail, read-only. `jobs/gmail.py` fetches the emails that look like job applications, from the day it was connected, when the user visits,
at most every 15 minutes, and `jobs/mail.py` reads them by keyword, adds missing applications and marks rejections. Trackr keeps the company,
job title and date, not the email.

It uses the same Google project as signing in (`GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`), or its own (`GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`).
In Google Cloud, turn on the Gmail API, add `https://<your site>/email/connected/` as an authorized redirect URI and publish the app, as a
connection made while it is in Testing ends after 7 days. Until Google verifies the app, people see a warning and at most 100 can connect.

## Company logos

Each company's logo is found once and kept in the `jobs_logo` table: from its own website (`jobs/site_icon.py`), or from Logo.dev where that
gives none or a bad one, for as long as the credits last. A hosted site does this by itself when somebody visits, and only for companies it
hasn't seen. `python manage.py store_logos` does it by hand, and `store_logos --wrong "Walmart"` replaces a wrong one with Logo.dev's.
