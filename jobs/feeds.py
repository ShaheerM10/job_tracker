"""Read companies' public job pages. One reader per hiring system, all giving jobs in the same shape."""
import html
import json
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urlsplit
from urllib.robotparser import RobotFileParser

import requests

from .places import countries_in

log = logging.getLogger(__name__)
NAMES = {
    'greenhouse': 'Greenhouse', 'lever': 'Lever', 'ashby': 'Ashby', 'workday': 'Workday', 'workable': 'Workable',
    'recruitee': 'Recruitee', 'personio': 'Personio', 'breezy': 'Breezy HR', 'teamtailor': 'Teamtailor',
    'rippling': 'Rippling', 'pinpoint': 'Pinpoint', 'bamboohr': 'BambooHR', 'paylocity': 'Paylocity',
}
# Their lists have no descriptions. Each one is fetched when somebody opens the job.
NO_DESCRIPTION = {'workday', 'breezy', 'rippling', 'bamboohr', 'paylocity'}
# How many companies to read at once. Systems that serve every company from one address get fewer.
# Workday runs on many separate servers (wd1, wd5...), and this is for each one.
WORKERS = {'workday': 3, 'bamboohr': 6, 'greenhouse': 6, 'ashby': 4, 'lever': 4, 'paylocity': 3, 'workable': 2, 'personio': 3,
           'recruitee': 3, 'teamtailor': 3, 'breezy': 3, 'rippling': 3, 'pinpoint': 1}
# Seconds between requests to one system. This grows when a system struggles and shrinks again when it recovers.
GAP = {'workday': .2}
USUAL_GAP, LONGEST_GAP = .1, 8
AGENT = 'Trackr/1.0'
DESCRIPTION_LENGTH = 6000
COMPANY_LIMIT = 6000  # jobs from one site
RECENT_DAYS, RECENT_PAGES = 14, 25  # how far a quick read of a Workday site goes


class Gone(Exception):
    """There is no such job page."""


class Unavailable(Exception):
    """It couldn't be read this time."""


class Unreadable(Unavailable):
    """It couldn't be read, for a reason that is about this company and not its hiring system."""


# ── Fetching ─────────────────────────────────────────────────
_local = threading.local()
_robots, _robots_lock = {}, threading.Lock()


def _session():
    if not hasattr(_local, 'session'):
        _local.session = requests.Session()
        _local.session.headers.update({'User-Agent': AGENT, 'Accept': 'application/json, text/html, */*'})
    return _local.session


def group(source, slug):
    """What shares a limit: the hiring system, or for Workday the server a company is on."""
    return f"workday:{slug.split('/')[1]}" if source == 'workday' else source


class Pace:
    """Spaces out requests to each system, across all the threads reading it."""

    def __init__(self):
        self.lock, self.next, self.gap = threading.Lock(), {}, {}

    def system(self, url):
        host = urlsplit(url).netloc
        if host.endswith('.myworkdayjobs.com'):
            return group('workday', host.replace('.', '/'))
        return next((s for s in NAMES if s in host), host)

    def least(self, system):
        return GAP.get(system.split(':')[0], USUAL_GAP)

    def wait(self, url):
        system = self.system(url)
        with self.lock:
            now = time.monotonic()
            start = max(now, self.next.get(system, 0))
            self.next[system] = start + self.gap.get(system, self.least(system))
        if start > now:
            time.sleep(start - now)

    def slower(self, url, pause=0):
        """Leave longer between requests, and make none at all for `pause` seconds."""
        system = self.system(url)
        with self.lock:
            now = time.monotonic()
            if pause and self.next.get(system, 0) > now + pause:
                return  # another thread has just been told the same
            self.gap[system] = min(self.gap.get(system, self.least(system)) * 2, LONGEST_GAP)
            self.next[system] = max(self.next.get(system, 0), now + pause)

    def fine(self, url):
        system = self.system(url)
        with self.lock:
            if system in self.gap:
                self.gap[system] = max(self.gap[system] * .97, self.least(system))


pace = Pace()


@contextmanager
def in_a_hurry():
    """For when somebody is waiting for the page: one quick try, with no pauses."""
    _local.hurry = True
    try:
        yield
    finally:
        _local.hurry = False


def _get(url, body=None, retries=5):
    """Fetch a page, waiting when a site says to slow down."""
    hurry = getattr(_local, 'hurry', False)
    retries, limit = (0, (4, 10)) if hurry else (retries, (8, 45))
    for attempt in range(retries + 1):
        if not hurry:
            pace.wait(url)
        try:
            r = (_session().post(url, json=body, timeout=limit) if body is not None
                 else _session().get(url, timeout=limit))
        except requests.Timeout:
            pace.slower(url)
            raise Unavailable(f'No answer in time from {url}')
        except requests.RequestException as e:
            raise Unavailable(str(e)[:200])
        if r.status_code in (404, 410):
            raise Gone(url)
        if r.status_code in (429, 502, 503) and attempt < retries:
            # Wait rather than give up, as a big company may be a hundred pages in.
            wait = str(r.headers.get('Retry-After', ''))
            pace.slower(url, min(int(wait), 120) if wait.isdigit() else min(5 * 2 ** attempt, 60))
            continue
        if r.status_code in (403, 429, 503):
            pace.slower(url)
        if r.status_code in (400, 401):
            raise Unreadable(f'{r.status_code} from {url}')
        if r.status_code >= 400:
            raise Unavailable(f'{r.status_code} from {url}')
        pace.fine(url)
        return r
    raise Unavailable(url)


def _json(url, body=None):
    try:
        return _get(url, body).json()
    except ValueError:
        raise Unreadable(f'{url} was not JSON')


def allowed(url):
    """Whether the site's robots.txt lets programs read this address."""
    parts = urlsplit(url)
    host = f'{parts.scheme}://{parts.netloc}'
    with _robots_lock:
        rules = _robots.get(host)
    if rules is None:
        rules = RobotFileParser()
        try:
            r = _session().get(host + '/robots.txt', timeout=(4, 8))
            text = r.text if r.ok and '<html' not in r.text[:500].lower() else ''
        except requests.RequestException:
            text = ''
        rules.parse(text.lower().splitlines())  # Workday site names vary in capitals
        with _robots_lock:
            if len(_robots) > 5000:
                _robots.clear()
            _robots[host] = rules
    return rules.can_fetch(AGENT.lower(), host.lower() + parts.path.lower())


# ── Text, dates and pay ──────────────────────────────────────
def plain(markup):
    """HTML to readable text, keeping line breaks and bullets."""
    text = re.sub(r'(?i)<li[^>]*>', '\n• ', str(markup or ''))
    text = re.sub(r'(?i)<br\s*/?>|</(?:p|div|li|ul|ol|h[1-6]|tr)>', '\n', text)
    text = html.unescape(re.sub(r'<[^>]+>', '', text)).replace('\xa0', ' ')
    lines = (re.sub(r'[ \t]+', ' ', line).strip() for line in text.splitlines())
    text = re.sub(r'•\s*\n+\s*', '• ', '\n'.join(lines))
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def _day(value):
    if not value:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000, timezone.utc).date()
        value = str(value).strip()
        if re.match(r'[A-Z][a-z]{2}, ', value):
            return parsedate_to_datetime(value).date()
        return date.fromisoformat(value[:10])
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def posted_text(text, today=None):
    """Workday's 'Posted 3 Days Ago'. '30+' becomes 31, the soonest it could have been."""
    text, today = str(text or '').lower(), today or date.today()
    if 'today' in text or 'just' in text:
        return today
    if 'yesterday' in text:
        return today - timedelta(days=1)
    found = re.search(r'(\d+)(\+?) day', text)
    return today - timedelta(days=int(found[1]) + bool(found[2])) if found else None


PAY = re.compile(r'[$£€]\s?\d{2,3}(?:,\d{3}|(?:\.\d+)?\s?[kK])(?:\.\d\d)?\s*(?:-|–|—|to|and)\s*[$£€]?\s?\d{2,3}(?:,\d{3}|(?:\.\d+)?\s?[kK])')


def pay_in(text):
    found = PAY.search(text or '')
    return found[0] if found else ''


def _range(low, high, currency='', per=''):
    try:
        low, high = float(low or 0), float(high or 0)
    except (TypeError, ValueError):
        return ''
    if not (low or high):
        return ''
    amount = f'{low:,.0f} – {high:,.0f}' if low and high and low != high else f'{low or high:,.0f}'
    return ' '.join(filter(None, [amount, str(currency or ''), f'per {str(per).lower()}' if per else '']))


def _setting(*values):
    value = ' '.join(str(v or '') for v in values).lower()
    return 'remote' if re.search(r'remote|fully', value) else 'hybrid' if 'hybrid' in value else ''


def kind(value, title):
    value = re.sub(r'[^a-z]', '', str(value or '').lower())
    if 'intern' in value.replace('international', '') or re.search(r'\bintern(?:ship)?\b|\bco-?op\b', title, re.I):
        return 'internship'
    if 'part' in value:
        return 'part_time'
    if re.search('contract|temp|fixedterm|freelance', value):
        return 'contract'
    return 'full_time' if re.search('full|permanent|regular', value) else ''


def _job(number, title, url, places=(), *, hint='', setting='', employment='', pay='', posted=None, text=None):
    """One job in the shape Trackr saves. `text` is None when the list doesn't include descriptions."""
    title = html.unescape(re.sub(r'\s+', ' ', str(title or ''))).strip()[:200]
    place = '; '.join(dict.fromkeys(re.sub(r'\s+', ' ', html.unescape(str(p))).strip() for p in places if p and str(p).strip()))
    return {
        'job_id': str(number)[-200:], 'title': title, 'url': str(url), 'location': place[:300],
        'countries': countries_in(place, str(hint or '')), 'setting': _setting(setting, place, title),
        'employment_type': kind(employment, title), 'pay': str(pay or pay_in(text))[:120],
        'posted': posted if isinstance(posted, date) else _day(posted),
        'description': None if text is None else text[:DESCRIPTION_LENGTH],
    }


def _place(*parts):
    return ', '.join(dict.fromkeys(str(p).strip() for p in parts if p and str(p).strip()))


# ── One reader per system: slug -> (company name or '', jobs, whether that is all of them) ──
def greenhouse(slug):
    data = _json(f'https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true')
    jobs = [_job(j['id'], j['title'], j['absolute_url'], [(j.get('location') or {}).get('name')],
                 posted=j.get('first_published') or j.get('updated_at'), text=plain(html.unescape(j.get('content') or '')))
            for j in data['jobs']]
    return next((j.get('company_name') for j in data['jobs']), ''), jobs, True


def lever(slug):
    jobs = []
    for j in _json(f'https://api.lever.co/v0/postings/{slug}?mode=json'):
        groups, r = j.get('categories') or {}, j.get('salaryRange') or {}
        text = '\n\n'.join(filter(None, [
            j.get('descriptionPlain') or plain(j.get('description')),
            *(f"{part.get('text', '')}\n{plain(part.get('content'))}" for part in j.get('lists') or []),
            j.get('additionalPlain')]))
        jobs.append(_job(j['id'], j['text'], j['hostedUrl'], groups.get('allLocations') or [groups.get('location')],
                         hint=j.get('country'), setting=j.get('workplaceType'), employment=groups.get('commitment'),
                         pay=_range(r.get('min'), r.get('max'), r.get('currency')), posted=j.get('createdAt'), text=text))
    return '', jobs, True


def ashby(slug):
    jobs = []
    for j in _json(f'https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true')['jobs']:
        if j.get('isListed') is False:
            continue
        jobs.append(_job(
            j.get('id') or j['jobUrl'], j['title'], j['jobUrl'],
            [j.get('location'), *(s.get('location') for s in j.get('secondaryLocations') or [])],
            hint=((j.get('address') or {}).get('postalAddress') or {}).get('addressCountry'),
            setting=j.get('workplaceType') or ('remote' if j.get('isRemote') else ''), employment=j.get('employmentType'),
            pay=(j.get('compensation') or {}).get('scrapeableCompensationSalarySummary'), posted=j.get('publishedAt'),
            text=j.get('descriptionPlain') or plain(j.get('descriptionHtml'))))
    return '', jobs, True


def _workday(slug):
    tenant, server, site = slug.split('/')
    base = f'https://{tenant}.{server}.myworkdayjobs.com'
    return base, f'{base}/wday/cxs/{tenant}/{site}', f'{base}/{site}'


def workday(slug, known=None):
    """Every job on the site or, given the job ids already `known`, only the newest ones.

    Workday gives 20 jobs at a time, newest first, so a quick read can stop at the first page with nothing new on it.
    """
    base, api, page = _workday(slug)
    # Companies list the sites that aren't for the public in robots.txt.
    if not allowed(page + '/') or not allowed(api + '/jobs'):
        raise Gone(page)
    posts, complete = {}, True
    recent = date.today() - timedelta(days=RECENT_DAYS)

    def nothing_new(batch):
        days = [posted_text(p.get('postedOn')) for p in batch]
        return (all(str(p.get('externalPath'))[-200:] in known for p in batch)
                or all(day and day < recent for day in days))

    def read(facets):
        """Every page of one search. Returns the first page."""
        nonlocal complete
        first = _json(api + '/jobs', {'appliedFacets': facets, 'limit': 20, 'offset': 0, 'searchText': ''})
        total, batch, offset = first.get('total') or 0, first.get('jobPostings') or [], 0  # later pages say 0
        while batch:
            for p in batch:
                if p.get('externalPath'):
                    posts.setdefault(p['externalPath'], p)
            offset += 20
            if offset >= min(total, 2000):
                break
            if len(posts) >= COMPANY_LIMIT or known is not None and (nothing_new(batch) or offset >= RECENT_PAGES * 20):
                complete = False
                break
            batch = _json(api + '/jobs', {'appliedFacets': facets, 'limit': 20, 'offset': offset, 'searchText': ''}).get('jobPostings') or []
        return first

    first = read({})
    if known is None and (first.get('total') or 0) >= 2000:
        # One search stops at 2,000, so go through the filter that covers the most jobs, one value at a time.
        options = [(f.get('facetParameter'), [v for v in f.get('values') or [] if v.get('id') and v.get('count')]) for f in first.get('facets') or []]
        name, values = max(options, key=lambda o: sum(v['count'] for v in o[1]), default=('', []))
        for value in values if name else ():
            if len(posts) >= COMPANY_LIMIT:
                complete = False
                break
            read({name: [value['id']]})
    jobs = []
    for path, p in posts.items():
        place, pieces = p.get('locationsText') or '', path.strip('/').split('/')
        if (not place or re.match(r'\d+ ', place)) and len(pieces) > 2:  # "3 Locations", but the address names the first
            place = unquote(pieces[1]).replace('-', ' ')
        jobs.append(_job(path, p.get('title'), page + path, [place], setting=p.get('remoteType'),
                         employment=p.get('timeType'), posted=posted_text(p.get('postedOn'))))
    return '', jobs, complete


def workable(slug):
    data, jobs = _json(f'https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true'), []
    for j in data.get('jobs') or []:
        places = [_place(p.get('city'), p.get('region'), p.get('country')) for p in j.get('locations') or [] if not p.get('hidden')]
        jobs.append(_job(j['shortcode'], j['title'], j['url'], places or [_place(j.get('city'), j.get('state'), j.get('country'))],
                         hint=j.get('country'), setting='remote' if j.get('telecommuting') else '', employment=j.get('employment_type'),
                         posted=j.get('published_on'), text=plain(j.get('description'))))
    return data.get('name') or '', jobs, True


def recruitee(slug):
    offers, jobs = _json(f'https://{slug}.recruitee.com/api/offers/').get('offers') or [], []
    for j in offers:
        s = j.get('salary') or {}
        jobs.append(_job(j['id'], j['title'], j['careers_url'], [j.get('location') or j.get('city')], hint=j.get('country_code'),
                         setting='remote' if j.get('remote') else 'hybrid' if j.get('hybrid') else '', employment=j.get('employment_type_code'),
                         pay=_range(s.get('min'), s.get('max'), s.get('currency'), s.get('period')), posted=j.get('published_at'),
                         text=plain(f"{j.get('description') or ''}\n{j.get('requirements') or ''}")))
    return next((j.get('company_name') for j in offers if j.get('company_name')), ''), jobs, True


def _xml(url):
    text = _get(url).content
    if b'<!ENTITY' in text[:5000]:
        raise Unavailable('Unexpected XML')
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        raise Unreadable(f'{url} was not XML')


def personio(slug):
    try:
        site = f'https://{slug}.jobs.personio.de'
        root = _xml(site + '/xml?language=en')
    except Gone:
        site = f'https://{slug}.jobs.personio.com'
        root = _xml(site + '/xml?language=en')
    jobs = []
    for p in root.iter('position'):
        text = '\n\n'.join(f"{d.findtext('name') or ''}\n{plain(d.findtext('value'))}" for d in p.iter('jobDescription'))
        jobs.append(_job(p.findtext('id'), p.findtext('name'), f"{site}/job/{p.findtext('id')}",
                         [p.findtext('office'), *(o.text for o in p.iterfind('additionalOffices/office'))],
                         employment=f"{p.findtext('employmentType') or ''} {p.findtext('schedule') or ''}", posted=p.findtext('createdAt'), text=text))
    return '', jobs, True


def breezy(slug):
    data = _json(f'https://{slug}.breezy.hr/json')
    jobs = []
    for j in data:
        places = [p for p in [j.get('location'), *(j.get('locations') or [])] if p]
        jobs.append(_job(j['id'], j['name'], j['url'], [p.get('name') for p in places],
                         hint=((j.get('location') or {}).get('country') or {}).get('id'),
                         setting='remote' if any(p.get('is_remote') for p in places) else '', employment=(j.get('type') or {}).get('name'),
                         pay=j.get('salary'), posted=j.get('published_date')))
    return next(((j.get('company') or {}).get('name') for j in data), ''), jobs, True


def teamtailor(slug):
    root, jobs = _xml(f'https://{slug}.teamtailor.com/jobs.rss'), []

    def inside(item, name):
        return [n.text for n in item.iter() if n.tag.rsplit('}', 1)[-1] == name and n.text]
    for item in root.iter('item'):
        cities, countries = inside(item, 'city'), inside(item, 'country')
        places = [_place(c, countries[i] if i < len(countries) else '') for i, c in enumerate(cities)] or countries
        jobs.append(_job(item.findtext('guid') or item.findtext('link'), item.findtext('title'), item.findtext('link'), places,
                         hint=countries[0] if countries else '', setting=' '.join(inside(item, 'remoteStatus')).replace('none', ''),
                         posted=item.findtext('pubDate'), text=plain(item.findtext('description'))))
    return '', jobs, True


def rippling(slug):
    jobs, page, pages = [], 0, 1
    while page < min(pages, COMPANY_LIMIT // 20):
        data = _json(f'https://ats.rippling.com/api/v2/board/{slug}/jobs?page={page}')
        pages, page = data.get('totalPages') or 1, page + 1
        for j in data.get('items') or []:
            places = j.get('locations') or []
            jobs.append(_job(j['id'], j['name'], j['url'], [p.get('name') for p in places],
                             hint=places[0].get('countryCode') if places else '', setting=' '.join(p.get('workplaceType') or '' for p in places)))
    return '', jobs, True


def pinpoint(slug):
    jobs = []
    for j in _json(f'https://{slug}.pinpointhq.com/postings.json')['data']:
        place = j.get('location') or {}
        text = '\n\n'.join(f"{j.get(part + '_header') or ''}\n{plain(j.get(part))}".strip()
                           for part in ('description', 'key_responsibilities', 'skills_knowledge_expertise', 'benefits') if j.get(part))
        jobs.append(_job(j['id'], j['title'], j['url'], [place.get('name') or _place(place.get('city'), place.get('province'))],
                         setting=j.get('workplace_type'), employment=j.get('employment_type'),
                         pay=(j.get('compensation') or '') if j.get('compensation_visible') else '', text=text))
    return '', jobs, True


def bamboohr(slug):
    jobs = []
    for j in _json(f'https://{slug}.bamboohr.com/careers/list').get('result') or []:
        near, far = j.get('location') or {}, j.get('atsLocation') or {}
        jobs.append(_job(j['id'], j['jobOpeningName'], f"https://{slug}.bamboohr.com/careers/{j['id']}",
                         [_place(near.get('city') or far.get('city'), near.get('state') or far.get('state') or far.get('province'), far.get('country'))],
                         hint=far.get('country'), setting='remote' if j.get('isRemote') else '',
                         employment=j.get('employmentStatusLabel')))
    return '', jobs, True


PAGE_DATA = re.compile(r'window\.pageData\s*=\s*(\{.*?\});\s*</script>', re.S)


def paylocity(slug):
    found, jobs = PAGE_DATA.search(_get(f'https://recruiting.paylocity.com/recruiting/jobs/All/{slug}/').text), []
    if not found:
        raise Unreadable('No jobs on the page')
    for j in json.loads(found[1]).get('Jobs') or []:
        place = j.get('JobLocation') or {}
        jobs.append(_job(j['JobId'], j.get('JobTitle'), f"https://recruiting.paylocity.com/recruiting/Jobs/Details/{j['JobId']}",
                         [_place(place.get('City'), place.get('State'), place.get('Country')) or j.get('LocationName')],
                         setting='remote' if j.get('IsRemote') else '', posted=j.get('PublishedDate')))
    return '', jobs, True


READERS = {'greenhouse': greenhouse, 'lever': lever, 'ashby': ashby, 'workday': workday, 'workable': workable, 'recruitee': recruitee,
           'personio': personio, 'breezy': breezy, 'teamtailor': teamtailor, 'rippling': rippling, 'pinpoint': pinpoint,
           'bamboohr': bamboohr, 'paylocity': paylocity}
SHARED = {'greenhouse': 'https://boards-api.greenhouse.io/v1/boards/x/jobs', 'lever': 'https://api.lever.co/v0/postings/x',
          'ashby': 'https://api.ashbyhq.com/posting-api/job-board/x', 'workable': 'https://apply.workable.com/api/v1/widget/accounts/x',
          'rippling': 'https://ats.rippling.com/api/v2/board/x/jobs', 'paylocity': 'https://recruiting.paylocity.com/recruiting/jobs/All/x/'}
OWN = {'recruitee': 'https://{}.recruitee.com/api/offers/', 'personio': 'https://{}.jobs.personio.de/xml', 'breezy': 'https://{}.breezy.hr/json',
       'teamtailor': 'https://{}.teamtailor.com/jobs.rss', 'pinpoint': 'https://{}.pinpointhq.com/postings.json',
       'bamboohr': 'https://{}.bamboohr.com/careers/list'}


def read(source, slug, known=None):
    """(company name or '', jobs, complete). Raises Gone or Unavailable."""
    page = SHARED.get(source) or OWN.get(source, '').format(slug)
    if page and not allowed(page):
        raise Unreadable(f"{page} doesn't allow automated reading")
    try:
        return workday(slug, known) if source == 'workday' else READERS[source](slug)
    except (KeyError, TypeError, AttributeError, ValueError, IndexError) as e:
        raise Unreadable(f'{source}/{slug} has changed format: {e!r}')


# ── One job's description, for systems that leave it out of the list ──
def _posting_data(page):
    """The schema.org description most job pages include for search engines."""
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            data = json.loads(block.strip(), strict=False)
        except ValueError:
            continue
        for item in data if isinstance(data, list) else data.get('@graph') or [data]:
            if isinstance(item, dict) and item.get('@type') == 'JobPosting':
                return item
    return {}


def posting(source, slug, number, url):
    """What the job's own page adds: {'description', and maybe 'location', 'countries', 'posted', 'employment_type', 'pay'}."""
    found = {}
    try:
        if source == 'workday':
            _, api, page = _workday(slug)
            if not allowed(page + '/'):
                raise Unreadable(f"{page} doesn't allow automated reading")
            info = _json(api + number)['jobPostingInfo']
            places = '; '.join(filter(None, [info.get('location'), *(info.get('additionalLocations') or [])]))[:300]
            text = info.get('jobDescription')
            found = {'location': places, 'countries': countries_in(places, (info.get('country') or {}).get('descriptor') or ''),
                     'posted': _day(info.get('startDate')), 'employment_type': kind(info.get('timeType'), info.get('title') or '')}
        elif source == 'rippling':
            info = _json(f'https://ats.rippling.com/api/v2/board/{slug}/jobs/{number}')
            text = info.get('description')
            text = '\n'.join(filter(None, [text.get('role'), text.get('company')])) if isinstance(text, dict) else text
            pay = next(iter(info.get('payRangeDetails') or []), {})
            label = info.get('employmentType')
            found = {'posted': _day(info.get('createdOn')), 'pay': _range(pay.get('rangeStart'), pay.get('rangeEnd'), pay.get('currency'), pay.get('frequency')),
                     'employment_type': kind(label.get('label') if isinstance(label, dict) else label, '')}
        elif source == 'bamboohr':
            info = _json(f'{url}/detail')['result']['jobOpening']
            text = info.get('description')
            found = {'posted': _day(info.get('datePosted')), 'pay': str(info.get('compensation') or '')[:120]}
        else:
            if source == 'stapply' and not allowed(url):
                raise Unreadable(f"{url} doesn't allow automated reading")
            info = _posting_data(_get(url).text)
            text = info.get('description')
            found = {'posted': _day(info.get('datePosted'))}
    except (KeyError, TypeError, AttributeError, ValueError) as e:
        raise Unavailable(f'{url} has changed format: {e!r}')
    text = plain(html.unescape(text) if '&lt;' in str(text)[:200] else text)[:DESCRIPTION_LENGTH]
    if not text:
        raise Unavailable(f'{url} has no description')
    found['pay'] = found.get('pay') or pay_in(text)
    return {**{k: v for k, v in found.items() if v}, 'description': text}
