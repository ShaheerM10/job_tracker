"""Jobs Trackr didn't collect itself, from the file Stapply publishes every day (https://data.stapply.ai, CC0).

The file has one part per hiring system. Only the columns needed are downloaded. Trackr's own copy of a job always wins:
the file adds what is missing. Descriptions belong to the employers and aren't covered by CC0. With JOB_FILE_TEXT=False they are
only read for the skills and experience they ask for, and not kept.
"""
import io
import logging
import re
import zlib
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from datetime import timezone as tz
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count
from django.utils import timezone

from . import feeds
from .models import Board, BoardJob, BoardJobText, FileRead

log = logging.getLogger(__name__)
SOURCE = 'stapply'
MANIFEST = 'https://storage.stapply.ai/jobs/v1/manifest.json'
COUNTRY = 'us'
CHECK_EVERY = timedelta(hours=1)
SAVE_AT_ONCE = 1000

# The parts that are read, most wanted first in case JOB_FILE_LIMIT is reached. Job boards, other countries' employment
# services and systems used mostly by restaurants, shops and schools are left out. None means the company's own site.
PARTS = {
    'tesla': None, 'apple': None, 'google': None, 'amazon': None, 'meta': None, 'uber': None, 'tiktok': None, 'bytedance': None,
    'shopify': None, 'greenhouse': 'Greenhouse', 'ashby': 'Ashby', 'lever': 'Lever', 'eightfold': 'Eightfold', 'gem': 'Gem',
    'rippling': 'Rippling', 'workday': 'Workday', 'oracle': 'Oracle', 'smartrecruiters': 'SmartRecruiters', 'icims': 'iCIMS',
    'phenom': 'Phenom', 'avature': 'Avature', 'talentbrew': 'TalentBrew', 'successfactors': 'SuccessFactors', 'jobvite': 'Jobvite',
    'taleo_enterprise': 'Taleo', 'taleo': 'Taleo', 'brassring': 'BrassRing', 'career_site': None, 'workable': 'Workable',
    'bamboohr': 'BambooHR', 'pinpoint': 'Pinpoint', 'breezy': 'Breezy HR', 'jazzhr': 'JazzHR', 'ukg': 'UKG', 'dayforce': 'Dayforce',
    'cornerstone': 'Cornerstone', 'clearcompany': 'ClearCompany', 'comeet': 'Comeet', 'teamtailor': 'Teamtailor',
    'recruitee': 'Recruitee', 'adp': 'ADP', 'paylocity': 'Paylocity', 'paycor': 'Paycor',
}
COLUMNS = ['url', 'uuid', 'title', 'company', 'ats_id', 'global_id', 'location', 'country_iso', 'is_remote', 'workplace_type', 'salary_min',
           'salary_max', 'salary_currency', 'salary_period', 'employment_type', 'posted_at', 'is_stale', 'description']


class Problem(Exception):
    """The file couldn't be read this time."""


def platform(slug):
    return PARTS.get(slug.partition(':')[0]) or 'Company site'


def due():
    """Whether to look for a new file."""
    wanted = settings.JOB_FILE == 'True' if settings.JOB_FILE else connection.vendor != 'sqlite'
    if not wanted or settings.COLLECT_LIVE:
        return False
    return not FileRead.objects.filter(part='', read_at__gt=timezone.now() - CHECK_EVERY).exists()


# ── Downloading ──────────────────────────────────────────────
class Remote(io.RawIOBase):
    """A file on the web, read a piece at a time, so that unwanted columns are never downloaded."""

    def __init__(self, url, size):
        self.url, self.size, self.at, self.etag = url, size, 0, None
        self.session = requests.Session()

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.at

    def seek(self, offset, whence=io.SEEK_SET):
        self.at = offset + (0, self.at, self.size)[whence]
        return self.at

    def readinto(self, buffer):
        data = self._fetch(self.at, min(self.at + len(buffer), self.size))
        buffer[:len(data)] = data
        self.at += len(data)
        return len(data)

    def _fetch(self, start, end):
        if start >= end:
            return b''
        problem = None
        for _ in range(4):
            try:
                r = self.session.get(self.url, timeout=(10, 120), headers={
                    'Range': f'bytes={start}-{end - 1}', 'User-Agent': feeds.AGENT, 'Accept-Encoding': 'identity'}, stream=True)
                with r:
                    if r.status_code != 206:
                        raise Problem(f'{r.status_code} from {self.url}')
                    # A new edition published half way through would give a mix of the two.
                    if self.etag not in (None, r.headers.get('ETag')):
                        raise Problem(f'{self.url} changed while it was being read')
                    self.etag = r.headers.get('ETag')
                    data = r.content
                if len(data) == end - start:
                    return data
                problem = 'a short answer'
            except requests.RequestException as e:
                problem = e
        raise Problem(f'{self.url}: {problem}')


def _manifest():
    try:
        r = requests.get(MANIFEST, timeout=60, headers={'User-Agent': feeds.AGENT})
        r.raise_for_status()
        found = r.json()
        return str(found.get('generated_at') or ''), found['by_ats']
    except (requests.RequestException, ValueError, KeyError, TypeError) as e:
        raise Problem(f'the list of parts: {e!r}')


def _rows(entry):
    """Every row of one part, as dicts."""
    import pyarrow.parquet as pq  # large, so only loaded when it is needed
    with Remote(entry['parquet'], entry['parquet_size_bytes']) as remote:
        try:
            table = pq.ParquetFile(remote, buffer_size=4 << 20, pre_buffer=False)  # otherwise a whole column is held in memory
            names = [c for c in COLUMNS if c in table.schema_arrow.names]
            if not {'url', 'title', 'company'} <= set(names):
                raise Problem(f"{entry['parquet']} has changed format")
            for batch in table.iter_batches(batch_size=2000, columns=names, use_threads=False):
                yield from batch.to_pylist()
        except (OSError, ValueError) as e:  # what pyarrow raises for a damaged file
            raise Problem(f"{entry['parquet']}: {e!r}")


# ── Choosing ─────────────────────────────────────────────────
def _plain(text):
    return re.sub(r'[\W_]+', ' ', str(text or '').lower()).strip()


def _keys(source, number, url, company, title, location):
    """Ways to recognise the same job elsewhere. Kept as numbers, as there can be a million."""
    keys = {hash((_plain(company), _plain(title), _plain(re.split(r'[;|]', location or '')[0])))}
    if source == 'workday' and '/job/' in url:  # one job can be on several of a company's sites
        keys.add(hash((urlsplit(url).netloc.lower(), url[url.index('/job/'):].split('?')[0].rstrip('/').lower())))
    elif source in feeds.READERS:
        keys.add(hash((source, str(number))))
    return keys


def _elsewhere(part):
    """The keys of every saved job that didn't come from this part."""
    keys = set()
    jobs = BoardJob.objects.exclude(board__source=SOURCE, board__slug__startswith=part + ':')
    for source, slug, *job in jobs.values_list('board__source', 'board__slug', 'job_id', 'url', 'board__name', 'title', 'location').iterator(5000):
        keys |= _keys(slug.partition(':')[0] if source == SOURCE else source, *job)
    return keys


def _first_seen(uuid):
    """The day a job was first in the file, which its UUIDv7 starts with. For companies that give no date, like Google."""
    try:
        return datetime.fromtimestamp(int(str(uuid).replace('-', '')[:12], 16) / 1000, tz.utc).date() if uuid else None
    except (ValueError, OverflowError, OSError):
        return None


def _wanted(row, oldest):
    """The row as a job, or None if it is closed, old or in another country."""
    if row.get('is_stale') or not (row['url'] or '').startswith('http') or not (row['title'] and row['company']):
        return None
    posted = feeds._day(str(row.get('posted_at') or '')) or _first_seen(row.get('uuid'))
    if posted and posted < oldest:
        return None
    period = str(row.get('salary_period') or '').lower()
    job = feeds._job(row.get('ats_id') or row['url'], row['title'], row['url'], [row.get('location')], hint=row.get('country_iso') or '',
                     setting='remote' if row.get('is_remote') else row.get('workplace_type') or '', employment=row.get('employment_type') or '',
                     pay=feeds._range(row.get('salary_min'), row.get('salary_max'), row.get('salary_currency') or '', period),
                     posted=min(posted, date.today()) if posted else None)
    # "Sheboygan, WI, us, Hybrid" and "Austin, TX | Reno, NV"
    where = re.sub(r', us(?=,|;|$|\s*\|)', '', job['location'])
    where = re.sub(r', (?:Hybrid|Remote|On-?site)$', '', where, flags=re.I)
    country = str(row.get('country_iso') or '').lower()
    if country == COUNTRY and f',{COUNTRY},' not in job['countries']:
        job['countries'] = f',{COUNTRY},'
    if country not in ('', COUNTRY) and not re.search('[;|]', job['location']):  # "Bogota, CO" isn't in Colorado
        return None
    job['location'] = re.sub(r'\s*\|\s*', '; ', where)
    return job if f',{COUNTRY},' in job['countries'] else None


# ── Saving ───────────────────────────────────────────────────
def _company(part, name):
    return f'{part}:{_plain(name) or name.lower()}'[:200]


def _read(part, entry, room):
    """Bring the saved jobs from one part in line with it. Returns how many there are now."""
    from . import boards
    oldest = date.today() - timedelta(days=settings.JOB_FILE_DAYS)
    companies = {b.slug: b for b in Board.objects.filter(source=SOURCE, slug__startswith=part + ':')}
    known = {(slug, n): (pk, digest) for pk, slug, n, digest in BoardJob.objects.filter(
        board__source=SOURCE, board__slug__startswith=part + ':').values_list('pk', 'board__slug', 'job_id', 'digest').iterator(5000)}
    # Saved before descriptions were kept, so only that is missing.
    bare = set(BoardJobText.objects.filter(job__board__source=SOURCE, job__board__slug__startswith=part + ':', packed=b'').values_list('pk', flat=True)) \
        if settings.JOB_FILE_TEXT else set()
    taken, seen, titles, waiting, texts_only = _elsewhere(part), set(), defaultdict(set), [], []
    first_time = not known

    def save():
        new, changed = [], []
        missing = {slug: name for slug, name, *_ in waiting if slug not in companies}
        made = Board.objects.bulk_create([Board(source=SOURCE, slug=slug, name=name, rank=boards._rank(name)) for slug, name in missing.items()])
        companies.update({b.slug: b for b in made})
        for slug, _, job, digest, description in waiting:
            row = BoardJob(board=companies[slug], digest=digest, senior=bool(boards.SENIOR.search(job['title'])), **job)
            text = None
            if description:
                text = boards._text(row, row.title, feeds.plain(description)[:feeds.DESCRIPTION_LENGTH])
                if not settings.JOB_FILE_TEXT:
                    text.packed = b''
                row.years, row.degree = text.needs['years'], text.needs['degree']
            if (slug, job['job_id']) in known:
                row.pk = known[slug, job['job_id']][0]
                changed.append((row, text))
            else:
                if not row.posted and not first_time:  # it wasn't there last time, so it is new
                    row.posted = date.today()
                new.append((row, text))
        BoardJob.objects.bulk_create([r for r, _ in new])
        dated = [r for r, _ in changed if r.posted]
        BoardJob.objects.bulk_update(dated, boards.ROW, batch_size=200)
        BoardJob.objects.bulk_update([r for r, _ in changed if not r.posted], [f for f in boards.ROW if f != 'posted'], batch_size=200)
        BoardJobText.objects.filter(pk__in=[r.pk for r, _ in changed]).delete()
        texts = [t for _, t in new + changed if t]
        for t in texts:
            t.job_id = t.job.pk
        BoardJobText.objects.bulk_create(texts)
        for rows, fresh in ((new, True), (changed, False)):
            boards._reindex([(r.pk, r.title, r.board.name, f"{r.location}\n{t.skills if t else ''}") for r, t in rows], fresh=fresh)
        waiting.clear()

    def fill():
        texts = [BoardJobText(pk=pk, packed=zlib.compress(feeds.plain(d)[:feeds.DESCRIPTION_LENGTH].encode())) for pk, d in texts_only]
        BoardJobText.objects.bulk_update(texts, ['packed'], batch_size=200)
        texts_only.clear()

    for row in _rows(entry):
        job = _wanted(row, oldest)
        if not job:
            continue
        name = ' '.join(str(row['company']).split())[:200]
        name = boards._pretty(name) if name.islower() else name
        slug = _company(part, name)
        keys = _keys(part, job['job_id'], job['url'], name, job['title'], job['location'])
        if keys & taken or (slug, job['job_id']) in seen:
            continue
        if len(seen) >= room:
            log.warning("Stopped at %s: JOB_FILE_LIMIT (%s jobs) was reached", part, settings.JOB_FILE_LIMIT)
            break
        taken |= keys
        seen.add((slug, job['job_id']))
        titles[slug].add(hash(job['title']))
        digest = boards._digest(SOURCE, job)
        del job['description']
        pk, before = known.get((slug, job['job_id']), (0, ''))
        if before == digest and pk in bare and row.get('description'):
            texts_only.append((pk, row['description']))
            if len(texts_only) >= SAVE_AT_ONCE:
                fill()
        if before != digest:
            waiting.append((slug, name, job, digest, row.get('description')))
            if len(waiting) >= SAVE_AT_ONCE:
                with transaction.atomic():
                    save()
    with transaction.atomic():
        save()
        fill()
        boards._forget([pk for key, (pk, _) in known.items() if key not in seen])
        counts = Counter(slug for slug, _ in seen)
        for slug, b in companies.items():
            b.job_count, b.rank, b.checked_at = counts[slug], boards._rank(b.name, len(titles[slug])), timezone.now()
        Board.objects.bulk_update([b for b in companies.values() if b.job_count], ['job_count', 'rank', 'checked_at'], batch_size=500)
        Board.objects.filter(pk__in=[b.pk for b in companies.values() if not b.job_count]).delete()
    return len(seen)


def _drop_old():
    """Remove jobs that have passed JOB_FILE_DAYS, in parts that aren't being published at the moment."""
    from . import boards
    old = BoardJob.objects.filter(board__source=SOURCE, posted__lt=date.today() - timedelta(days=settings.JOB_FILE_DAYS))
    pks = list(old.values_list('pk', flat=True))
    if pks:
        boards._forget(pks)
        for b in Board.objects.filter(source=SOURCE).annotate(n=Count('jobs')).iterator():
            if b.n != b.job_count:
                Board.objects.filter(pk=b.pk).update(job_count=b.n)


def update(say=lambda text: None):
    """Read every part that has changed since last time."""
    try:
        edition, entries = _manifest()
    except Problem as e:
        log.warning("Stapply's file: %s", e)
        say(f"The daily file couldn't be read: {e}")
        return
    say(f'The latest file was made at {edition[:16]} UTC.')
    _drop_old()
    before = dict(FileRead.objects.values_list('part', 'edition'))
    failed = False
    for part in PARTS:
        entry = entries.get(part)
        if not entry or not entry.get('parquet') or not entry.get('parquet_size_bytes'):
            continue
        this = f"{str(entry.get('parquet_sha256') or edition)[:64]} {settings.JOB_FILE_DAYS} {settings.JOB_FILE_LIMIT} {settings.JOB_FILE_TEXT}"
        if before.get(part) == this:
            continue
        room = settings.JOB_FILE_LIMIT - BoardJob.objects.filter(board__source=SOURCE).exclude(board__slug__startswith=part + ':').count()
        if room <= 0:
            say('The limit has been reached, so the rest were left out.')
            break
        say(f'{part}: reading…')
        try:
            n = _read(part, entry, room)
        except Problem as e:
            failed = True
            log.warning("Stapply's file: %s", e)
            say(f'{part}: left for later. {e}')
            continue
        FileRead.objects.update_or_create(part=part, defaults={'edition': this, 'read_at': timezone.now()})
        say(f'{part}: {n:,} jobs Trackr was missing')
    FileRead.objects.update_or_create(part='', defaults={'edition': '' if failed else edition[:100], 'read_at': timezone.now()})
