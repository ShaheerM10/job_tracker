"""Search JSearch for jobs, keeping the ones you can apply to with the employer or on LinkedIn."""
import hashlib
import re
from datetime import date, datetime, timedelta, timezone

import requests
from django.conf import settings
from django.core.cache import cache

from . import boards
from .apply_links import best_link, board_name
from .companies import tier
from .company_size import stated_size
from .resume_match import job_needs

COUNTRIES = [
    ('us', 'United States'), ('ca', 'Canada'), ('gb', 'United Kingdom'), ('ie', 'Ireland'),
    ('de', 'Germany'), ('fr', 'France'), ('nl', 'Netherlands'), ('es', 'Spain'), ('it', 'Italy'),
    ('ae', 'UAE'), ('sa', 'Saudi Arabia'), ('pk', 'Pakistan'), ('in', 'India'),
    ('sg', 'Singapore'), ('au', 'Australia'), ('nz', 'New Zealand'),
]
DATES = [('week', 'Last 7 days'), ('today', 'Last 24 hours'), ('3days', 'Last 3 days'),
         ('14days', 'Last 14 days'), ('month', 'Last 30 days'), ('all', 'Any time'),
         ('days', 'Choose number of days…'), ('range', 'Choose dates…')]
TYPES = [('', 'Any type'), ('FULLTIME', 'Full-time'), ('PARTTIME', 'Part-time'),
         ('CONTRACTOR', 'Contract'), ('INTERN', 'Internship')]
LEVELS = [('', 'Any experience'), ('no_experience', 'No experience'),
          ('under_3_years_experience', 'Under 3 years'),
          ('more_than_3_years_experience', 'Over 3 years'), ('no_degree', 'No degree needed')]

EMPLOYMENT_TYPES = {'FULLTIME': 'full_time', 'PARTTIME': 'part_time',
                    'CONTRACTOR': 'contract', 'INTERN': 'internship'}
CACHE_SECONDS = 60 * 60
USER_DAILY_LIMIT = 20  # JSearch requests, not searches
ENOUGH_JOBS = 5
LINKEDIN_CURSOR = 'linkedin:'
OWN_CURSOR = 'trackr:'


class JobSearchError(Exception):
    """Carries a message that is safe to show the user."""


def _has(text, term):
    return re.search(rf'(?<!\w){re.escape(term)}(?!\w)', text, re.I) is not None


def relevance(title, keywords):
    """How much of what was typed is in the title, from 0 to 1."""
    words = [w for w in re.split(r'[\s,]+', keywords) if w]
    return sum(_has(title, w) for w in words) / len(words) if words else 0


# Words that say little about the field: "engineer" alone doesn't make a chemical job fit a search for "data engineer".
GENERIC = set("""engineer engineering developer development manager management analyst specialist coordinator associate assistant
technician lead senior sr junior jr staff principal director head intern internship entry level officer consultant administrator
supervisor representative operator planner architect i ii iii iv""".split())
NEAR = [{'data', 'analytics', 'analyst', 'bi', 'etl', 'database', 'databases', 'big data'}, {'software', 'backend', 'frontend', 'full stack', 'firmware'},
        {'ml', 'ai', 'machine learning', 'deep learning'}, {'hr', 'people', 'recruiter', 'recruiting', 'talent'}]


def field_words(keywords):
    """The words that say which field is wanted, each with its near-equivalents."""
    out = []
    for options in boards._words(keywords):
        if not GENERIC & set(options):
            out.append(sorted(set(options).union(*(g for g in NEAR if g & set(options)))))
    return out


def in_field(job, keywords):
    """Whether a job is in the field that was searched for. Tools like Kafka may be named only in the posting."""
    wanted = field_words(keywords)
    if not wanted:
        words = boards._words(keywords)
        return not words or any(_has(job['title'], w) for options in words for w in options)
    return any(_has(job['title'], w) or boards._is_skill([w]) and _has(job['description'], w) and w != 'data' for options in wanted for w in options)


def exact(title, keywords):
    return all(any(_has(title, w) for w in options) for options in boards._words(keywords))


def excluded(title, exclude):
    return any(_has(title, w.strip()) for w in exclude.split(',') if w.strip())


def date_window(params, today):
    """Returns (JSearch's date_posted value, earliest date, latest date).

    JSearch only knows a few windows. For anything else, ask for the smallest one that
    covers it and trim the results to the dates afterwards.
    """
    choice = params.get('date', '') or 'week'
    if choice in ('today', '3days', 'week', 'month', 'all'):
        return choice, None, None
    end = None
    if choice == 'range':
        try:
            start = date.fromisoformat(params.get('from', ''))
            end = date.fromisoformat(params['to']) if params.get('to') else None
        except ValueError:
            raise JobSearchError('Choose a start date.')
        if start > today:
            raise JobSearchError('The start date is in the future.')
        if end and end < start:
            raise JobSearchError('The end date is before the start date.')
    else:
        try:
            days = 14 if choice == '14days' else int(params.get('days', ''))
        except ValueError:
            days = 0
        if not 1 <= days <= 365:
            raise JobSearchError('Enter a number of days from 1 to 365.')
        start = today - timedelta(days=days)
    age = (today - start).days
    window = next((name for limit, name in ((2, '3days'), (6, 'week'), (29, 'month')) if age <= limit), 'all')
    return window, start, end


def build_query(params, today):
    """Turn the page's filters into JSearch parameters."""
    what = params.get('keywords', '').strip()[:200]
    company = params.get('company', '')
    if not what and not company and not boards.chosen(params):
        raise JobSearchError('Enter a skill or job title, or choose a company.')
    what = f'{what or "jobs"} at {company}' if company else what
    location = params.get('location', '').strip()[:100]

    def pick(name, choices):
        value = params.get(name, '')
        return value if value in dict(choices) else choices[0][0]

    query = {
        'query': f'{what} in {location}' if location else what,
        'country': pick('country', COUNTRIES),
        'date_posted': date_window(params, today)[0],
        'employment_types': pick('type', TYPES),
        'job_requirements': pick('level', LEVELS),
        'work_from_home': 'true' if params.get('remote') else '',
        'cursor': params.get('cursor', ''),
    }
    return {k: v for k, v in query.items() if v}


def _fetch(query):
    # Either an OpenWeb Ninja key or a RapidAPI key works.
    if settings.JSEARCH_API_KEY:
        url = 'https://api.openwebninja.com/jsearch/search-v2'
        headers = {'x-api-key': settings.JSEARCH_API_KEY}
    elif settings.RAPIDAPI_KEY:
        url = 'https://jsearch.p.rapidapi.com/search-v2'
        headers = {'x-rapidapi-key': settings.RAPIDAPI_KEY, 'x-rapidapi-host': 'jsearch.p.rapidapi.com'}
    else:
        raise JobSearchError('Job search is not set up yet: JSEARCH_API_KEY is missing.')
    try:
        # Stay under gunicorn's 30-second worker timeout.
        r = requests.get(url, params=query, headers=headers, timeout=(5, 20))
    except requests.Timeout:
        raise JobSearchError('JSearch took too long. Try again.')
    except requests.RequestException:
        raise JobSearchError('Could not reach JSearch.')
    if r.status_code in (401, 403):
        raise JobSearchError('JSearch rejected the API key.')
    if r.status_code == 429:
        raise JobSearchError('The JSearch request limit has been reached. Try again later.')
    try:
        body = r.json()
        # Jobs may arrive as data: [...] or data: {jobs: [...], cursor}.
        data = body['data']
        jobs, cursor = (data, None) if isinstance(data, list) else (data['jobs'], data.get('cursor'))
        if not r.ok or not isinstance(jobs, list):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise JobSearchError(f'JSearch returned an unexpected response ({r.status_code}).')
    return jobs, cursor or body.get('cursor') or ''


def _salary(j):
    if j.get('job_salary_string'):
        return j['job_salary_string']
    amounts = [f'{n:,.0f}' for n in (j.get('job_min_salary'), j.get('job_max_salary'))
               if isinstance(n, (int, float)) and n]
    if not amounts:
        return ''
    period = j.get('job_salary_period')
    return ' – '.join(amounts) + (f' / {period.lower()}' if period else '')


def _lines(items, limit=14):
    return [str(i).strip() for i in items if str(i or '').strip()][:limit] if isinstance(items, list) else []


def _clean(j):
    highlights = j.get('job_highlights') if isinstance(j.get('job_highlights'), dict) else {}
    link, platform = best_link(j)
    logo = j.get('employer_logo') or ''
    types = j.get('job_employment_types') or []
    stamp = j.get('job_posted_at_timestamp')
    place = j.get('job_location') or ', '.join(
        p for p in (j.get('job_city'), j.get('job_state'), j.get('job_country')) if p)
    return {
        'id': j.get('job_id') or link,
        # Lengths match the JobApplication columns these can be saved to.
        'title': (j.get('job_title') or '')[:200],
        'company': (j.get('employer_name') or '')[:200],
        'location': place[:200],
        'website': j.get('employer_website') or '',
        'logo': logo if logo.startswith('https://') else '',
        'requirements': _lines(highlights.get('Qualifications')),
        'duties': _lines(highlights.get('Responsibilities')),
        'benefits': (_lines(j.get('benefits_extended')) or _lines(j.get('job_benefits_strings'))
                     or _lines(highlights.get('Benefits')))[:10],
        'arrangement': str(j.get('work_arrangement') or ''),
        'seniority': str(j.get('seniority_level') or ''),
        'employees': stated_size(j.get('job_description')) or 0,
        'needs': job_needs(j),
        'salary_range': _salary(j)[:120],
        'link': link,
        'platform': platform,
        'tier': tier(j.get('employer_name') or ''),
        'description': j.get('job_description') or '',
        'employment_type': EMPLOYMENT_TYPES.get(types[0], '') if types else '',
        'type_label': j.get('job_employment_type') or '',
        'remote': bool(j.get('job_is_remote')),
        'posted': j.get('job_posted_at') or '',
        'posted_ts': stamp if isinstance(stamp, (int, float)) else 0,
    }


def _page(query, user_id, today):
    """One page of jobs you can apply to properly. Cached, so repeats don't use a request."""
    # Hashed so any characters in the search are safe in a cache key.
    key = 'jsearch-5:' + hashlib.sha256(repr(sorted(query.items())).encode()).hexdigest()
    page = cache.get(key)
    if page is None:
        count_key = f'jsearch-count:{user_id}:{today}'
        cache.add(count_key, 0, 60 * 60 * 24)
        if cache.get(count_key, 0) >= USER_DAILY_LIMIT:
            raise JobSearchError(f'You have used your {USER_DAILY_LIMIT} searches for today.')
        raw, cursor = _fetch(query)
        cache.set(count_key, cache.get(count_key, 0) + 1, 60 * 60 * 24)
        cleaned = [_clean(j) for j in raw]
        page = {'jobs': [j for j in cleaned if j['link']], 'cursor': cursor if raw else '',
                'boards': [board_name(r) for r, j in zip(raw, cleaned) if not j['link']],
                # Jobs only seen on other job boards, without a link.
                'unlinked': [{**j, 'platform': '', 'seen_on': board_name(r) or 'another job board'} for r, j in zip(raw, cleaned) if not j['link']]}
        cache.set(key, page, CACHE_SECONDS)
    return page


def _on_linkedin(query, cursor=''):
    # JSearch limits results to one site when the search ends with "via <site>".
    query = {**query, 'query': query['query'] + ' via linkedin'}
    query.pop('cursor', None)
    return {**query, 'cursor': cursor} if cursor else query


def _find(query, user_id, today, enough=ENOUGH_JOBS):
    """A page of jobs, topped up from LinkedIn when most of it was on other job boards."""
    cursor = query.get('cursor', '')
    if cursor.startswith(LINKEDIN_CURSOR):
        page = _page(_on_linkedin(query, cursor.removeprefix(LINKEDIN_CURSOR)), user_id, today)
        return {**page, 'cursor': page['cursor'] and LINKEDIN_CURSOR + page['cursor']}
    page = _page(query, user_id, today)
    if len(page['jobs']) >= enough or not page['boards']:
        return page
    try:
        extra = _page(_on_linkedin(query), user_id, today)
    except JobSearchError:
        return page  # keep what was found
    def same(job):
        return job['title'].lower(), job['company'].lower(), job['location'].lower()
    seen = {same(j) for j in page['jobs']}
    return {'jobs': page['jobs'] + [j for j in extra['jobs'] if same(j) not in seen], 'boards': page['boards'],
            'unlinked': page['unlinked'] + extra['unlinked'],
            'cursor': LINKEDIN_CURSOR + extra['cursor'] if extra['cursor'] else page['cursor']}


def _company_words(name):
    words = re.findall(r'\w+', name.lower())
    while len(words) > 1 and words[-1] in {'inc', 'llc', 'ltd', 'corp', 'corporation', 'co', 'company', 'plc', 'gmbh', 'the'}:
        words.pop()
    return words


def same_company(wanted, name):
    """Whether "Tesla" and "Tesla Motors, Inc." are the same company."""
    a, b = _company_words(wanted), _company_words(name)
    return bool(a and b) and (a == b[:len(a)] or b == a[:len(b)])


def _wider(params, user_id, today, enough=ENOUGH_JOBS):
    """Jobs from JSearch, for the companies Trackr doesn't collect itself."""
    result = _find(build_query(params, today), user_id, today, enough)
    _, start, end = date_window(params, today)

    def in_window(job):
        if not start:
            return True
        if not job['posted_ts']:
            return False
        # JSearch dates are whole days in UTC.
        posted = datetime.fromtimestamp(job['posted_ts'], timezone.utc).date()
        return posted >= start and (not end or posted <= end)

    def wanted(jobs):
        return [{**j, 'score': relevance(j['title'], params.get('keywords', ''))} for j in jobs
                if not excluded(j['title'], params.get('exclude', ''))
                and (not params.get('company') or same_company(params['company'], j['company']))]

    kept = [j for j in result['jobs'] if in_window(j)]
    jobs, other_boards = wanted(kept), result['boards']
    if params.get('company'):
        # The company is known, so a copy on a job board still shows that the job exists. It is shown once, without that link.
        titles = {j['title'].lower() for j in jobs}
        for j in wanted(j for j in result['unlinked'] if in_window(j)):
            if j['title'].lower() not in titles:
                titles.add(j['title'].lower())
                jobs.append(j)
        other_boards = []
    return {'jobs': jobs, 'cursor': result['cursor'], 'outside_dates': len(result['jobs']) - len(kept),
            'other_boards': other_boards}


def search(params, user_id, today, resume=None):
    """Trackr's own collection first, joined by JSearch. "Load more" goes through the collection, then JSearch.

    JSearch takes seconds, so the page asks twice: part=own for the collection, then part=outside for the rest."""
    params = dict(params.items())
    part, own_total = params.pop('part', ''), params.pop('own_total', '')
    params.pop('company', None)
    # With companies chosen, JSearch is only needed for one Trackr has no jobs from.
    missing = boards.not_collected(boards.chosen(params))
    if missing:
        params['company'] = missing[0]
    ask_jsearch = bool(missing) or not boards.chosen(params)
    cursor = params.get('cursor', '')
    offset = 0
    if cursor.startswith(OWN_CURSOR):
        offset, _, cursor = cursor.removeprefix(OWN_CURSOR).partition(':')
        offset = int(offset) if offset.isdigit() else 0
    elif cursor:
        return {**_wider(params, user_id, today), 'total': None, 'notice': ''}
    build_query({**params, 'cursor': ''}, today)  # refuses a search that makes no sense

    window, start, end = date_window(params, today)
    days = {'today': 1, '3days': 3, 'week': 7, 'month': 30}.get(window)
    if not start and days:
        start = today - timedelta(days=days)
    if part == 'outside':
        total, jobs, at = int(own_total) if own_total.isdigit() else 0, [], []
    else:
        total, jobs, at = boards.find(params, today, start, end, resume, offset)
    wider = {'jobs': [], 'cursor': cursor, 'outside_dates': 0, 'other_boards': []}
    notice = f'Only {missing[0]} was looked up outside our own collection.' if len(missing) > 1 else ''
    if not offset and ask_jsearch and part != 'own':
        try:
            # With plenty found already, don't spend a second request on LinkedIn.
            wider = _wider({**params, 'cursor': ''}, user_id, today, 0 if total >= 20 else ENOUGH_JOBS)
        except JobSearchError as e:
            if not total:
                raise
            notice = str(e)
        wider['jobs'] = [j for j in wider['jobs'] if not boards.have(j['title'], j['company'])]
        keywords = params.get('keywords', '').strip()
        if missing and keywords:
            wider['jobs'] = [j for j in wider['jobs'] if in_field(j, keywords)]
        # "data engineer" becomes "data": few matches, so look for the company's other jobs in the same field.
        field = ' '.join(w for w in re.split(r'[\s,/]+', keywords) if field_words(w))
        if missing and field and field.lower() != keywords.lower() and len(wider['jobs']) < ENOUGH_JOBS:
            try:
                more = _wider({**params, 'keywords': field, 'cursor': LINKEDIN_CURSOR}, user_id, today)['jobs']
            except JobSearchError:
                more = []
            seen = {(j['title'].lower(), j['location'].lower()) for j in wider['jobs']}
            titles = {j['title'].lower() for j in wider['jobs']}
            linked = {j['title'].lower() for j in more if j['link']}
            wider['jobs'] = [j for j in wider['jobs'] if j['link'] or j['title'].lower() not in linked]
            wider['jobs'] += [j for j in more if in_field(j, keywords) and (j['title'].lower(), j['location'].lower()) not in seen
                              and (j['link'] or j['title'].lower() not in titles)]
        if missing and keywords:
            wider['jobs'] = [{**j, 'related': not exact(j['title'], keywords)} for j in wider['jobs']]
    after = offset + boards.PAGE
    return {**wider, 'jobs': jobs + wider['jobs'], 'total': total, 'notice': notice, 'companies': at,
            'elsewhere': missing[0] if missing else '', 'ask_outside': part == 'own' and not offset and ask_jsearch,
            'cursor': f"{OWN_CURSOR}{after}:{wider['cursor']}" if after < total else wider['cursor']}
