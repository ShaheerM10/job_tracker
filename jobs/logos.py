"""Company logos, each found once and then kept in the database.

The first run goes through every company Trackr knows, and later ones only through those it hasn't seen. The logo comes from
the company's own website (site_icon.py). Where that gives none, or a bad one, Logo.dev is asked, companies people applied to
first, for as long as its credits last. Until then the page uses Logo.dev's image links, which are free.
"""
import hashlib
import json
import logging
import queue
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import quote, urlsplit

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.db.models import Min, OuterRef, Subquery, Sum
from django.utils import timezone

from . import site_icon
from .company_size import _core, _domain
from .models import Board, BoardJob, FileRead, JobApplication, Logo

log = logging.getLogger(__name__)
API = 'https://api.logo.dev/v2/brands/logo'
IMAGES = 'https://img.logo.dev/'
SIZE = 128
LARGEST = 2_000_000  # bytes
MISSING_FOR = timedelta(days=90)  # before asking Logo.dev again about a company it doesn't have
PAUSED = 'logos-paused'
GAP = .7  # seconds between companies, as Logo.dev allows 100 a minute
AT_ONCE, BATCH = 16, 96  # websites read at the same time, and companies saved together
RUN = 'logos'  # the row that says a run is going, or when the last one finished
SILENT = timedelta(minutes=6)  # a run that hasn't been heard from for this long was stopped
AGAIN = timedelta(hours=6)

# A page of results shows 50 companies. Ones the run hasn't reached are done one at a time in the background.
_queue, _waiting, _lock = queue.Queue(), set(), threading.Lock()
_worker = None


def key(company):
    return ' '.join(company.split()).lower()[:200]


def _is_site(company):
    """"Chess.com" is its own address."""
    return bool(re.fullmatch(r'(?:[a-z0-9-]+\.)+(?:com|org|net|io|ai|co|dev|app|us)', key(company)))


def link(company):
    """Logo.dev's own copy, for one that isn't stored. It answers 404 if there is none, and the page shows a letter."""
    if not settings.LOGO_DEV_KEY or not key(company):
        return ''
    name = quote(key(company), safe='')
    return f"{IMAGES}{name if _is_site(company) else 'name/' + name}?token={quote(settings.LOGO_DEV_KEY)}&size={SIZE}&format=png&fallback=404"


def _pause(seconds, why):
    log.warning('Logos are paused: %s', why)
    cache.set(PAUSED, True, seconds)


def _fetch(company):
    """Ask Logo.dev for this company's logo and store the answer, which costs 2 credits. None if there isn't an answer yet."""
    r = requests.get(API, params={'domain' if _is_site(company) else 'name': ' '.join(company.split())[:200]},
                     headers={'Authorization': f'Bearer {settings.LOGO_DEV_SECRET_KEY}'}, timeout=(3, 8))
    image = b''
    if r.status_code == 200:
        found = (r.json().get('data') or {}).get('url') or ''
        if urlsplit(found).scheme != 'https' or urlsplit(found).hostname != 'img.logo.dev':
            return None
        # requests adds these to the ones already in the link.
        file = requests.get(found, params={'format': 'webp', 'size': SIZE}, timeout=(3, 8))
        image = site_icon.tidy(file.content[:LARGEST], square=False) if file.status_code == 200 else None
        if not image:
            return None
    elif r.status_code in (401, 402, 403):  # a wrong key, or out of credits until they renew
        _pause(6 * 3600, f'Logo.dev answered {r.status_code}')
        return None
    elif r.status_code == 429:
        _pause(60, 'too many at once')
        return None
    elif r.status_code != 404:  # 202 means they are still finding it
        return None
    return Logo.objects.update_or_create(company=key(company), defaults={
        'image': image, 'kind': 'image/webp' if image else '', 'source': 'logo.dev' if image else '', 'asked': True, 'checked_at': timezone.now()})[0]


def _try(company):
    try:
        return _fetch(company)
    except (requests.RequestException, ValueError, AttributeError) as e:
        log.warning('No logo for %s: %s', key(company), type(e).__name__)
        return None


# ── Which website ────────────────────────────────────────────
# Sites that run other companies' job pages, whose icon would be the wrong one.
HOSTS = re.compile(
    r'(?:^|\.)(?:greenhouse|lever|ashbyhq|myworkday(?:jobs|site)?|workday|icims|smartrecruiters|jobvite|workable|successfactors|sapsf|oraclecloud|taleo|'
    r'brassring|avature|bamboohr|breezy|applytojob|jazzhr|rippling|recruitee|teamtailor|personio|pinpointhq|paylocity|adp|ultipro|ukg|dayforcehcm|dayforce|'
    r'phenompeople|phenom|eightfold|gem|csod|cornerstoneondemand|clearcompany|comeet|paycor(?:online)?|paycomonline|talentbrew|radancy|jobs2web|hirebridge|'
    r'linkedin|indeed|github|notion|google|myshopify|wixsite|webflow|squarespace|wordpress|hibob|gusto|trinethire|isolvedhire|applicantpro|governmentjobs|'
    r'schooljobs|silkroad|kenexa|peopleadmin|selectminds|njoyn|zohorecruit|freshteam|welcometothejungle|bit|tinyurl)\.', re.I)
SHORT = {'co', 'com', 'org', 'net', 'ac', 'gov', 'edu'}


def _main(host):
    """careers.walmart.com -> walmart.com"""
    parts = host.split('.')
    return '.'.join(parts[-3:] if len(parts) > 2 and len(parts[-1]) == 2 and parts[-2] in SHORT else parts[-2:])


def _someone_elses(site, name):
    """Whether this address runs job pages for others. Google's own jobs are at google.com, though."""
    found = HOSTS.search(site)
    return bool(found) and site_icon.squash(found[0]) != site_icon.squash(_core(name))


def _from_wikidata(names):
    """{name: website} for the companies among these, by Wikidata. The best known when several share a name."""
    forms = {f for n in names for f in (n, _core(n)) if f}
    labels = ' '.join(f'{json.dumps(f)}@{lang}' for f in sorted(forms) for lang in ('en', 'mul'))
    r = requests.post('https://query.wikidata.org/sparql', timeout=(5, 50), headers={'Accept': 'application/sparql-results+json', 'User-Agent': site_icon.AGENT}, data={
        'query': f'''SELECT ?name ?site ?links WHERE {{
  VALUES ?name {{ {labels} }} ?item rdfs:label ?name ; wdt:P856 ?site ; wikibase:sitelinks ?links .
  FILTER EXISTS {{ ?item wdt:P1128|wdt:P452|wdt:P1454|wdt:P169|wdt:P749|wdt:P414 ?company . }}
}} LIMIT 5000'''})
    r.raise_for_status()
    best = {}
    for row in r.json()['results']['bindings']:
        name, site, links = row['name']['value'], _domain(row['site']['value']), int(row['links']['value'])
        if site and not _someone_elses(site, name) and links >= best.get(name, ('', -1))[1]:
            best[name] = (site, links)
    return {n: (best.get(n) or best.get(_core(n)))[0] for n in names if n in best or _core(n) in best}


def _from_jobs(names):
    """{name: website} for companies whose jobs are on their own site."""
    first = BoardJob.objects.filter(board=OuterRef('pk')).values('url')[:1]
    out = {}
    for name, url in Board.objects.filter(name__in=names, job_count__gt=0).annotate(first=Subquery(first)).values_list('name', 'first'):
        site = _domain(url)
        if site and not _someone_elses(site, name):
            out.setdefault(name, _main(site))
    return out


def _scrape(names):
    """{name: (image or None, website)}. Leaves out those that should be tried another time."""
    own = _from_jobs(names)
    try:
        known = _from_wikidata([n for n in names if not _is_site(n)])
    except (requests.RequestException, ValueError, KeyError) as e:
        log.warning('Wikidata could not be asked for websites: %s', type(e).__name__)
        known = None

    def one(name):
        core, tried = site_icon.squash(_core(name)), set()
        for site, sure, guessed in ((key(name) if _is_site(name) else '', True, False), (own.get(name), False, False),
                                    ((known or {}).get(name), True, False), (f'{core}.com' if core else '', False, True)):
            if site and site not in tried:
                tried.add(site)
                image = site_icon.icon(core, site, sure, guessed)
                if image:
                    return name, (image, site)
        return name, (None, '')

    with ThreadPoolExecutor(AT_ONCE) as pool:
        found = dict(pool.map(one, names))
    return {n: f for n, f in found.items() if f[0] or known is not None}


def _keep(found):
    """Save what was scraped. The same picture at two websites is a website builder's, so nobody's logo."""
    rows = []
    for name, (image, site) in found.items():
        mark = hashlib.sha256(image).hexdigest() if image else ''
        if image:
            others = Logo.objects.filter(mark=mark).exclude(site=site)
            if others.exists() or any(r.mark == mark and r.site != site for r in rows):
                others.filter(source='website').update(image=b'', kind='', source='')
                for r in rows:
                    if r.mark == mark:
                        r.image, r.kind, r.source = b'', '', ''
                image = None
        rows.append(Logo(company=key(name), image=image or b'', kind='image/webp' if image else '', source='website' if image else '',
                         site=site, mark=mark, checked_at=timezone.now()))
    Logo.objects.bulk_create(rows, ignore_conflicts=True)


# ── The run ──────────────────────────────────────────────────
def _new(names):
    """These companies in order, without repeats and those already looked for."""
    done, out = set(Logo.objects.values_list('company', flat=True)), []
    for name in names:
        name = ' '.join(name.split())
        if key(name) and key(name) not in done:
            done.add(key(name))
            out.append(name)
    return out


def _applied():
    return JobApplication.objects.order_by('-applied_date').values_list('company', flat=True)


def _all():
    return Board.objects.filter(job_count__gt=0).values('name').annotate(rank=Min('rank'), n=Sum('job_count')).order_by('rank', '-n').values_list('name', flat=True)


def _claim():
    """Whether this process may run. Only one does at a time."""
    now = timezone.now()
    row, made = FileRead.objects.get_or_create(part=RUN, defaults={'edition': 'going', 'read_at': now})
    return made or bool(FileRead.objects.filter(pk=row.pk).filter(read_at=row.read_at).exclude(edition='going', read_at__gt=now - SILENT)
                        .update(edition='going', read_at=now))


def _alive():
    FileRead.objects.filter(part=RUN).update(read_at=timezone.now())


def _ask_logo_dev(names, say):
    """Fill the gaps in this order, until the credits run out."""
    if not settings.LOGO_DEV_SECRET_KEY:
        return
    gaps = set(Logo.objects.filter(image=b'', asked=False).values_list('company', flat=True))
    got = 0
    for i, name in enumerate(dict.fromkeys(' '.join(n.split()) for n in names)):
        if key(name) not in gaps:
            continue
        if cache.get(PAUSED):
            break
        gaps.discard(key(name))
        row = _try(name)
        got += bool(row and row.image)
        time.sleep(GAP)
        if i % 20 == 0:
            _alive()
    if got:
        say(f'{got:,} from Logo.dev')


def run(say=lambda text: None):
    """Find the logo of every company that hasn't been looked for."""
    if not _claim():
        say('It is already running.')
        return
    try:
        for names in (list(_applied()), list(_all())):
            todo = _new(names)
            say(f'{len(todo):,} companies to look for')
            for i in range(0, len(todo), BATCH):
                part = todo[i:i + BATCH]
                _keep(_scrape(part))
                _alive()
                say(f'{min(i + BATCH, len(todo)):,} done')
            _ask_logo_dev(names, say)
    finally:
        FileRead.objects.filter(part=RUN).update(edition='', read_at=timezone.now())


def run_in_background():
    """Start a run if there hasn't been one for a while, or the last was cut short by a new version of the site."""
    if not settings.STORE_LOGOS:
        return
    last = FileRead.objects.filter(part=RUN).first()
    if last is None or last.read_at < timezone.now() - (SILENT if last.edition else AGAIN):
        subprocess.Popen([sys.executable, str(settings.BASE_DIR / 'manage.py'), 'store_logos'], cwd=settings.BASE_DIR,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


# ── One company, as it is seen ───────────────────────────────
def _one(company):
    if not Logo.objects.filter(company=key(company)).exists():
        _keep(_scrape([' '.join(company.split())]))
    if settings.LOGO_DEV_SECRET_KEY and not cache.get(PAUSED) and Logo.objects.filter(company=key(company), image=b'').exists():
        _try(company)
        time.sleep(GAP)


def _work():
    """Store the companies in the queue, and stop when there have been none for a while."""
    global _worker
    while True:
        try:
            company = _queue.get(timeout=20)
        except queue.Empty:
            with _lock:
                if _queue.empty():
                    _worker = None
                    connection.close()
                    return
            continue
        try:
            _one(company)
        except Exception:
            log.exception('Could not store the logo of %s', company)
            connection.close()
        finally:
            with _lock:
                _waiting.discard(key(company))


def later(company):
    """Store this company's logo in the background."""
    global _worker
    with _lock:
        if key(company) in _waiting or len(_waiting) >= 500:
            return
        _waiting.add(key(company))
        _queue.put(company)
        if _worker is None:
            _worker = threading.Thread(target=_work, daemon=True)
            _worker.start()


def stored(company):
    """The stored logo, or None if there isn't one yet. Its `image` is empty if nobody has one."""
    name = key(company)
    if not name:
        return None
    logo = Logo.objects.filter(company=name).first()
    if logo and (logo.image or logo.asked and logo.checked_at > timezone.now() - MISSING_FOR):
        return logo
    if settings.STORE_LOGOS and (not logo or settings.LOGO_DEV_SECRET_KEY and not cache.get(PAUSED)):
        later(company)
    return None


def replace(company):
    """Get Logo.dev's logo in place of a wrong one."""
    return _try(company)
