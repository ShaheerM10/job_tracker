"""Trackr's own job collection, read straight from companies' public job pages.

boards.txt lists the companies and feeds.py reads their pages. Collecting runs as its own process
(manage.py collect_jobs), so the site stays quick while it works. Everything is saved in the database,
with a full-text index on SQLite so that searching a million jobs is fast.
"""
import fcntl
import hashlib
import logging
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from django.conf import settings
from django.db import InterfaceError, OperationalError, connection, transaction
from django.db.models import BooleanField, Case, Count, F, IntegerField, Min, Q, Sum, Value, When
from django.db.models.expressions import RawSQL
from django.utils import timezone as dj_timezone

from . import feeds, stapply
from .companies import tier
from .models import Board, BoardJob, BoardJobText
from .places import UNSURE, place_query
from .resume_match import ALIASES, job_needs, match

log = logging.getLogger(__name__)
KEEP_DAYS = 365  # companies leave some openings up for months, but older ones are rarely real
PAGE = 50
FEWER_COMPANIES = 300  # for a hosted database, which is usually small
FILL_PER_RUN = 3000  # descriptions fetched ahead of time for well-known companies
SENIOR = re.compile(r'\b(?:senior|sr|staff|principal|lead|director|head|vp|president|chief|manager)\b', re.I)


# ── The list of companies ────────────────────────────────────
def _listed():
    """[(source, slug, name or '')] from boards.txt, best first."""
    rows, seen = [], set()
    for line in (Path(__file__).parent / 'boards.txt').read_text(encoding='utf-8').splitlines():
        parts = line.split(maxsplit=2)
        if len(parts) >= 2 and parts[0] in feeds.READERS and (parts[0], parts[1].lower()) not in seen:
            seen.add((parts[0], parts[1].lower()))
            rows.append((parts[0], parts[1], parts[2].strip() if len(parts) > 2 else ''))
    limit = settings.JOB_COMPANIES or (0 if connection.vendor == 'sqlite' else FEWER_COMPANIES)
    return rows[:limit] if limit else rows


def _pretty(slug):
    words = re.sub(r'[-_.]+', ' ', slug.split('/')[0]).strip() or slug
    return words.title() if words.islower() else words


def _rank(name, titles=0):
    """0 top, 1 well known, 2 large, 3 everyone else, 4 staffing agency."""
    return {3: 0, 2: 1, 0: 4, None: 2 if titles >= 60 else 3}[tier(name)]


def sync_list():
    """Make the saved companies match boards.txt."""
    listed = {(source, slug): (place, name[:200]) for place, (source, slug, name) in enumerate(_listed())}
    saved = {(b.source, b.slug): b for b in Board.objects.exclude(source=stapply.SOURCE)}
    for key, board in saved.items():
        if key not in listed:
            _forget(list(board.jobs.values_list('pk', flat=True)))
            board.delete()
    Board.objects.bulk_create([Board(source=s, slug=g, listed_name=name, name=name or _pretty(g), place=place, rank=_rank(name or _pretty(g)))
                               for (s, g), (place, name) in listed.items() if (s, g) not in saved], batch_size=1000)
    changed = []
    for key, board in saved.items():
        if key in listed and (board.place, board.listed_name) != listed[key]:
            board.place, board.listed_name = listed[key]
            if board.listed_name:
                board.name = board.listed_name
                board.rank = _rank(board.name)
            changed.append(board)
    Board.objects.bulk_update(changed, ['place', 'name', 'listed_name', 'rank'], batch_size=500)


# ── The search index (SQLite only) ───────────────────────────
_index = {}


def has_index():
    """Whether the full-text index exists. Without it, searches look at titles, companies and skills only."""
    name = connection.settings_dict['NAME']
    if name not in _index:
        with connection.cursor() as c:
            _index[name] = connection.vendor == 'sqlite' and 'jobs_search' in connection.introspection.table_names(c)
    return _index[name]


def _forget(pks):
    """Delete jobs, and their entries in the index."""
    for i in range(0, len(pks), 500):
        part = pks[i:i + 500]
        if has_index():
            with connection.cursor() as c:
                c.execute(f"DELETE FROM jobs_search WHERE rowid IN ({','.join(['%s'] * len(part))})", part)
        BoardJob.objects.filter(pk__in=part).delete()


def _reindex(entries, fresh):
    """entries: [(pk, title, company, body)]. `fresh` means none are in the index yet."""
    if not entries or not has_index():
        return
    with connection.cursor() as c:
        if not fresh:
            c.executemany('DELETE FROM jobs_search WHERE rowid = %s', [(e[0],) for e in entries])
        c.executemany('INSERT INTO jobs_search (rowid, title, company, body) VALUES (%s, %s, %s, %s)', entries)


# ── Saving ───────────────────────────────────────────────────
ROW = ['title', 'url', 'location', 'countries', 'setting', 'employment_type', 'pay', 'posted', 'years', 'degree', 'senior', 'digest']


def _settle_countries(jobs):
    """Places nobody could name ("Store 214", "Main Office") are taken to be where the company's other jobs are."""
    known = Counter(code for j in jobs for code in j['countries'].strip(',').split(',') if code and code != UNSURE)
    usual = f',{known.most_common(1)[0][0]},' if known else ''
    for j in jobs:
        if j['countries'] == UNSURE:
            j['countries'] = usual


def _digest(source, job):
    skip = {'posted'} if source == 'workday' else set()  # "Posted 3 days ago" changes every day
    return hashlib.md5(repr(sorted((k, v) for k, v in job.items() if k not in skip)).encode(), usedforsecurity=False).hexdigest()[:16]


def _text(job, title, description):
    needs = job_needs({'job_title': title, 'job_description': description})
    return BoardJobText(job=job, packed=zlib.compress(description.encode()), needs=needs,
                        skills=' | '.join(needs['required'] + needs['preferred']))


def _save(board, name, jobs, complete=True, full=False):
    """Bring one company's saved jobs in line with what its page lists now. Jobs are only removed after a `complete` read."""
    now = dj_timezone.now()
    seen_before = board.full_check if board.source == 'workday' else board.checked_at
    if name and not board.listed_name:
        board.name = str(name).strip()[:200] or board.name
    oldest = date.today() - timedelta(days=KEEP_DAYS)
    jobs = {j['job_id']: j for j in jobs if j['title'] and (not j['posted'] or j['posted'] >= oldest)}
    _settle_countries(list(jobs.values()))
    known = {n: (pk, digest) for pk, n, digest in board.jobs.values_list('pk', 'job_id', 'digest')}

    new, changed, texts = [], [], []
    for number, job in jobs.items():
        digest = _digest(board.source, job)
        if known.get(number, (0, ''))[1] == digest:
            continue
        description = job.pop('description')
        row = BoardJob(board=board, digest=digest, senior=bool(SENIOR.search(job['title'])), **job)
        if description:
            text = _text(row, row.title, description)
            row.years, row.degree = text.needs['years'], text.needs['degree']
            texts.append((text, description))
        if number in known:
            row.pk = known[number][0]
            changed.append((row, description))
        else:
            if not row.posted and seen_before:  # it wasn't there last time, so it is new
                row.posted = date.today()
            new.append((row, description))

    with transaction.atomic():
        if complete:
            _forget([pk for n, (pk, _) in known.items() if n not in jobs])
        BoardJob.objects.bulk_create([row for row, _ in new], batch_size=500)
        if changed:
            # Dates that aren't in the feed, and Workday's rounded ones, are kept from when the job was first seen.
            keep = set() if board.source not in feeds.NO_DESCRIPTION else {'posted', 'years', 'degree'}
            BoardJob.objects.bulk_update([row for row, _ in changed], [f for f in ROW if f not in keep], batch_size=200)
            BoardJobText.objects.filter(job__in=[t.job for t, _ in texts if t.job in {r for r, _ in changed}]).delete()
        for text, _ in texts:
            text.job_id = text.job.pk
        BoardJobText.objects.bulk_create([t for t, _ in texts], batch_size=200)
        _reindex([(r.pk, r.title, board.name, f"{r.location}\n{d or ''}") for r, d in new], fresh=True)
        _reindex([(r.pk, r.title, board.name, f"{r.location}\n{d or ''}") for r, d in changed], fresh=False)
        board.job_count = board.jobs.count() if not complete else len(jobs)
        rank = _rank(board.name, len({j['title'] for j in jobs.values()}))
        board.rank = rank if complete else min(rank, board.rank)  # a quick read doesn't show how big a company is
        wait = 12 if board.rank < 2 else 24 if board.job_count else 72
        if complete or full:
            board.full_check = now
        board.checked_at, board.next_check, board.failures = now, now + timedelta(hours=wait), 0
        board.save(update_fields=['name', 'job_count', 'rank', 'checked_at', 'next_check', 'full_check', 'failures'])


def _save_failure(board, gone):
    """Try again later: soon after a passing problem, in a week when there is no such page."""
    now = dj_timezone.now()
    board.checked_at, board.failures = now, min(board.failures + 1, 100)
    board.next_check = now + (timedelta(days=7) if gone else timedelta(hours=min(2 ** (board.failures - 1), 96)))
    if gone and board.failures >= 3 and board.job_count:  # it has probably moved to another system
        _forget(list(board.jobs.values_list('pk', flat=True)))
        board.job_count = 0
    board.save(update_fields=['checked_at', 'next_check', 'failures', 'job_count'])


def _save_posting(job, found):
    """Add a description fetched from the job's own page."""
    description = found.pop('description')
    if found.get('countries') == UNSURE:
        del found['countries']
    for field, value in found.items():
        setattr(job, field, value)
    text = _text(job, job.title, description)
    job.years, job.degree = text.needs['years'], text.needs['degree']
    with transaction.atomic():
        job.save(update_fields=[*found, 'years', 'degree'])
        text.save()
        _reindex([(job.pk, job.title, job.board.name, f'{job.location}\n{description}')], fresh=False)
    job.text = text


def load_posting(job):
    """Fetch a description now, for someone who has opened the job.

    Returns whether there is one, or None if the job has closed, in which case it is removed."""
    if hasattr(job, 'text') and job.text.packed:
        return True
    try:
        _save_posting(job, feeds.posting(job.board.source, job.board.slug, job.job_id, job.url))
    except feeds.Gone:
        _forget([job.pk])
        return None
    except feeds.Unavailable as e:
        log.info('No description: %s', e)
        return False
    return True


# ── Collecting ───────────────────────────────────────────────
def _ours():
    """The companies this computer reads. See COLLECT_WORKDAY in settings."""
    if settings.COLLECT_LIVE:
        return Board.objects.filter(source='workday')
    own = Board.objects.exclude(source=stapply.SOURCE)
    return own if connection.vendor == 'sqlite' or settings.COLLECT_WORKDAY else own.exclude(source='workday')


def _due():
    return _ours().filter(Q(next_check=None) | Q(next_check__lte=dj_timezone.now()))


REST_AFTER = 10  # failures in a row
RETRY_AFTER = 15  # companies
FULL_EVERY = timedelta(days=4)  # how often every page of a Workday site is read, which is how closed jobs are noticed
FULL_AT_ONCE = 60  # then look for new jobs elsewhere again
RESTS = (60, 180, 600, 1200)  # seconds; a system still failing after these is left for the next run


def _name(group):
    source, _, server = group.partition(':')
    return feeds.NAMES[source] + (f' ({server})' if server else '')


def _known(board):
    """The ids of a company's saved jobs. Runs in a worker thread, which has its own database connection."""
    return set(board.jobs.values_list('job_id', flat=True)) if board.job_count else set()


def _read_all(boards, results, full=False):
    """Read companies in worker threads, a few at a time per system, putting (board, outcome) on `results`.

    A system that keeps failing gets a rest, then another go. Companies that fail are tried once more a little later.
    """
    by_source = defaultdict(list)
    for board in boards:
        by_source[feeds.group(board.source, board.slug)].append(board)
    lock = threading.Lock()
    state = {source: {'bad': 0, 'rests': 0, 'until': 0} for source in by_source}

    def failed(source, waiting, problem):
        with lock:
            now, s = time.monotonic(), state[source]
            s['bad'] += 1
            if s['bad'] < REST_AFTER or now < s['until']:
                return
            s['bad'] = 0
            if s['rests'] < len(RESTS):
                log.warning('%s is struggling, so it gets a %d minute rest. Last problem: %s', _name(source), RESTS[s['rests']] // 60, problem)
                s['until'] = now + RESTS[s['rests']]
                s['rests'] += 1
            else:
                log.warning('%s stopped answering, so it was left for later. Last problem: %s', _name(source), problem)
                waiting.clear()

    def work(*args):
        try:
            read_group(*args)
        finally:
            connection.close()

    def read_group(source, waiting, again):
        while True:
            time.sleep(max(state[source]['until'] - time.monotonic(), 0))
            try:
                board = waiting.popleft()
            except IndexError:
                return
            try:
                known = None if full or board.source != 'workday' else _known(board)
                outcome = feeds.read(board.source, board.slug, known)
            except (feeds.Gone, feeds.Unreadable) as e:
                outcome = e
            except feeds.Unavailable as e:
                outcome = e
                if board.pk not in again:  # a second failure is more likely about the company than the system
                    failed(source, waiting, e)
                    again.add(board.pk)
                    waiting.insert(min(RETRY_AFTER, len(waiting)), board)
                    continue
            except Exception as e:  # one odd page shouldn't stop the rest
                log.exception('Could not read %s/%s', source, board.slug)
                outcome = feeds.Unreadable(str(e))
            if not isinstance(outcome, feeds.Unavailable):
                with lock:
                    state[source].update(bad=0)
                    if not isinstance(outcome, Exception) and outcome[1]:
                        state[source]['rests'] = 0
            results.put((board, outcome))

    threads = []
    for source, group in by_source.items():
        waiting, again = deque(group), set()
        threads += [threading.Thread(target=work, args=(source, waiting, again), daemon=True) for _ in range(min(feeds.WORKERS[source.split(':')[0]], len(group)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    results.put(None)


def _run(boards, full=False):
    """Read these companies and save what they list. All saving happens in this thread."""
    results = queue.Queue(maxsize=60)
    threading.Thread(target=_read_all, args=(boards, results, full), daemon=True).start()
    while (result := results.get()) is not None:
        board, outcome = result
        try:
            if isinstance(outcome, Exception):
                log.info('%s/%s: %s', board.source, board.slug, outcome)
                _save_failure(board, isinstance(outcome, feeds.Gone))
            else:
                try:
                    _save(board, *outcome, full=full)
                except (OperationalError, InterfaceError):  # the connection dropped, so try once more on a new one
                    connection.close()
                    _save(board, *outcome, full=full)
        except Exception:
            log.exception('Could not save %s/%s', board.source, board.slug)


def _need_full():
    """Workday sites whose every page is due a read. Ones that are failing wait for their next check."""
    return _ours().filter(source='workday', failures=0).exclude(checked_at=None).filter(
        Q(full_check=None) | Q(full_check__lt=dj_timezone.now() - FULL_EVERY)).order_by('place')


def collect():
    """Get the newest jobs from every company that is due, then fill in the older ones a few companies at a time."""
    if settings.COLLECT_LIVE:  # the site keeps the list itself, and may have failed to read these
        _ours().filter(failures__gt=0).update(next_check=None)
    else:
        sync_list()
    # The daily file only adds what is missing, so on a new site it has to wait for Trackr's own jobs. After that it is by far the quicker.
    if stapply.due() and _ours().filter(job_count__gt=0).exists():
        stapply.update()
    _run(list(_due().order_by('place')))
    if stapply.due():
        stapply.update()
    _fill()
    tried = set()
    while boards := list(_need_full().exclude(pk__in=tried)[:FULL_AT_ONCE]):
        tried.update(b.pk for b in boards)
        _run(boards, full=True)
        _run(list(_due().order_by('place')))


def _fill():
    """Fetch missing descriptions for the newest jobs at well-known companies, so they can be matched to a resume."""
    live = settings.COLLECT_LIVE  # the site can't fetch these itself when a job is opened, so go further
    jobs = BoardJob.objects.select_related('board').filter(
        text=None, board__in=_ours().filter(source__in=feeds.NO_DESCRIPTION, rank__lte=3 if live else 1),
        posted__gte=date.today() - timedelta(days=14 if live else 30)).order_by(*(['board__rank'] if live else []), '-posted')
    bad = 0
    for job in list(jobs[:FILL_PER_RUN]):
        bad = bad + 1 if load_posting(job) is False else 0
        if bad >= 25:
            return
        time.sleep(.1)


def _lock_file():
    place = hashlib.md5(str(settings.BASE_DIR).encode(), usedforsecurity=False).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / f"trackr-collect-{place}{'-live' if settings.COLLECT_LIVE else ''}.lock"


@contextmanager
def only_one():
    """Yields whether this is the only collector running. The lock goes away by itself if the process dies."""
    with open(_lock_file(), 'a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True


def running():
    with only_one() as free:
        return not free


def collect_in_background():
    """Start collecting if anything is due and it isn't already running."""
    if settings.COLLECT_JOBS and not running() and (_due().exists() or _need_full().exists() or stapply.due() or not Board.objects.exists()):
        subprocess.Popen([sys.executable, str(settings.BASE_DIR / 'manage.py'), 'collect_jobs'], cwd=settings.BASE_DIR,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


def progress():
    totals = _ours().aggregate(done=Count('checked_at'), total=Count('pk'), due=Count(
        'pk', filter=Q(next_check=None) | Q(next_check__lte=dj_timezone.now())))
    return {**totals, 'jobs': Board.objects.aggregate(n=Sum('job_count'))['n'] or 0, 'running': running()}


# ── Searching ────────────────────────────────────────────────
SAME = [{'engineer', 'engineering', 'developer', 'swe'}, {'analyst'}, {'analytics', 'analysis'},
        {'scientist', 'science'}, {'manager', 'management'}, {'designer', 'design'}, {'intern', 'internship'},
        {'ml', 'machine learning'}, {'ai', 'artificial intelligence'}, {'frontend', 'front-end', 'front end'},
        {'backend', 'back-end', 'back end'}, {'fullstack', 'full-stack', 'full stack'}, {'senior', 'sr'}, {'junior', 'jr'},
        {'nurse', 'nursing', 'rn'}, {'accountant', 'accounting'}, {'teacher', 'teaching'}, {'driver', 'driving'}]
SKIP = {'and', 'or', 'in', 'at', 'the', 'of', 'for', 'a', 'an', 'job', 'jobs', 'role', 'roles', 'with', 'to'}


def _words(keywords):
    """Each word typed, with its near-equivalents and plural."""
    out = []
    for w in re.split(r'[\s,/]+', keywords.lower()):
        if not re.search(r'\w', w) or w in SKIP:
            continue
        single = w[:-1] if len(w) > 4 and w.endswith('s') and not w.endswith('ss') else w
        group = next((g for g in SAME if w in g or single in g), {w, single})
        out.append(sorted(group | {g + 's' for g in group if len(g) > 3 and g[-1].isalpha() and g[-1] != 's'} | {w}))
    return out[:8]


# Titles for the same kind of work: an Analytics Engineer is a data engineer.
FIELDS = [{'data', 'analytics', 'bi', 'etl', 'database', 'databases', 'big data', 'business intelligence'},
          {'software', 'backend', 'back-end', 'back end', 'frontend', 'front-end', 'front end', 'fullstack', 'full-stack', 'full stack'},
          {'ml', 'ai', 'machine learning', 'artificial intelligence', 'deep learning'}]
COMMON = set().union(*SAME, *FIELDS)
# Products and languages ("Python", "Tableau") have capitals in the skills list. The rest ("payroll", "scrum") are kinds of work.
TOOLS = {a.lower() for a, forms in ALIASES.items() if any(ch.isupper() for ch in forms[0])} | {'dbt'}
TOOL_PHRASES = ('power bi', 'google analytics', 'sql server', 'spring boot', 'react native', 'power query', 'google cloud')


def _parts(keywords):
    """[(near-equivalents of a word, those that count in a title, where to look)] for each word typed.

    The kind of work must be in the title. Other names can be the company's, and tools can be anywhere in the posting.
    """
    in_phrase = {w for phrase in TOOL_PHRASES if phrase in ' '.join(keywords.lower().split()) for w in phrase.split()}
    out = []
    for options in _words(keywords):
        if any(o in TOOLS or o in in_phrase for o in options):
            out.append((options, options, 'anywhere'))
        elif COMMON & set(options):
            near = set(options).union(*(g for g in FIELDS if g & set(options))) if 'analyst' not in options else options
            out.append((options, sorted(near), 'title'))
        else:
            out.append((options, options, 'company'))
    return out


def _is_skill(options):
    return any(o in ALIASES for o in options)


def _phrase(options):
    """Any of these, in the index's query language."""
    parts = []
    for option in options:
        tokens = re.findall(r'[\w+#]+', option)
        if tokens:
            parts.append('(' + ' AND '.join(f'"{t}"' for t in tokens) + ')')
    return '(' + ' OR '.join(parts) + ')' if parts else '("")'


def _in(columns, options):
    return f'{{{columns}}} : {_phrase(options)}'


ROWS = 'jobs_boardjob.id IN (SELECT rowid FROM jobs_search WHERE jobs_search MATCH %s)'


def _contains(options, *fields):
    """Any of these in any of the fields. Short ones must be whole words, or "bi" would be in "mobile"."""
    edge = r'\y' if connection.vendor == 'postgresql' else r'\b'
    q = Q()
    for option in options:
        for field in fields:
            q |= Q(**{f'{field}__iregex': f'{edge}{option}{edge}'} if len(option) < 4 and option.isalnum() else {f'{field}__icontains': option})
    return q


def chosen(params):
    """The companies picked in the company filter."""
    return [c.strip() for c in params.get('companies', '').split('|') if c.strip()][:30]


def _boards_named(names):
    q = Q(pk__in=[])
    for name in names:
        q |= Q(name__iexact=name)
    return Board.objects.filter(q)


def not_collected(names):
    """The ones Trackr has no jobs from."""
    have = {n.lower() for n in _boards_named(names).filter(job_count__gt=0).values_list('name', flat=True)}
    return [n for n in names if n.lower() not in have]


def _merged(rows, order, limit):
    """[(name, jobs, rank)] with a company's several job pages added together."""
    out = {}
    for name, jobs, rank in rows:
        c = out.setdefault(name.lower(), {'name': name, 'jobs': 0, 'rank': rank})
        c['jobs'] += jobs
        c['rank'] = min(c['rank'], rank)
    return [{'name': c['name'], 'jobs': c['jobs']} for c in sorted(out.values(), key=order)[:limit]]


def companies(text):
    """Companies whose name has this in it, for the company filter."""
    text = text.strip()
    if len(text) < 2:
        return []
    rows = Board.objects.filter(name__icontains=text, job_count__gt=0).order_by('rank', '-job_count').values_list('name', 'job_count', 'rank')[:500]
    return _merged(rows, lambda c: (not c['name'].lower().startswith(text.lower()), c['rank'], -c['jobs']), 12)


def _matching(params):
    """(jobs that have the keywords, a condition for having them all in the title or company name), or None."""
    words = _parts(params.get('keywords', ''))
    if not words and not (chosen(params) and not params.get('keywords', '').strip()):
        return None
    jobs = BoardJob.objects.all()
    unwanted = [w.strip().lower() for w in params.get('exclude', '').split(',') if re.search(r'\w', w)]
    if has_index():
        columns = {'title': 'title', 'company': 'title company', 'anywhere': 'title company body'}
        jobs = jobs.extra(where=[ROWS], params=[' AND '.join(_in(columns[place], near) for _, near, place in words)]) if words else jobs
        if unwanted:
            jobs = jobs.extra(where=['NOT ' + ROWS], params=[_in('title', [w + end for w in unwanted for end in ('', 's')])])
        return jobs, RawSQL(ROWS, [' AND '.join(_in('title' if place == 'title' else 'title company', options) for options, _, place in words)],
                            output_field=BooleanField()) if words else None
    named = Q()
    for options, near, place in words:
        fits = _contains(near, 'title')
        if place == 'title':
            named &= _contains(options, 'title')
        else:
            at = Q(board__in=list(Board.objects.filter(_contains(options, 'name')).values_list('pk', flat=True)))
            named &= fits | at
            fits |= at
        if place == 'anywhere':
            fits |= Q(pk__in=BoardJobText.objects.filter(_contains(options, 'skills')).values('pk'))
        jobs = jobs.filter(fits)
    for w in unwanted:
        jobs = jobs.exclude(title__icontains=w)
    return jobs, named if words else None


def find(params, today, start=None, end=None, resume=None, offset=0):
    """(how many saved jobs fit, one page of them best first, the companies they are at)."""
    found = _matching(params)
    if found is None:
        return 0, [], []
    jobs, named = found
    country = params.get('country') or 'us'
    jobs = jobs.filter(Q(countries__contains=f',{country},') | Q(countries=''))
    if params.get('location', '').strip():
        jobs = jobs.filter(place_query(params['location'], country))
    if start:
        jobs = jobs.filter(posted__gte=start)
    if end:
        jobs = jobs.filter(posted__lte=end)
    if params.get('remote'):
        jobs = jobs.filter(setting='remote')
    kind = {'FULLTIME': 'full_time', 'PARTTIME': 'part_time', 'CONTRACTOR': 'contract', 'INTERN': 'internship'}.get(params.get('type', ''))
    if kind:  # many companies leave full-time unsaid
        jobs = jobs.filter(employment_type__in=[kind, ''] if kind == 'full_time' else [kind])
    level = {'no_experience': Q(senior=False) & (Q(years=None) | Q(years=0)),
             'under_3_years_experience': Q(senior=False) & (Q(years=None) | Q(years__lte=3)),
             'more_than_3_years_experience': Q(senior=True) | Q(years__gte=3),
             'no_degree': Q(degree=None) | Q(degree=0)}.get(params.get('level', ''))
    if level:
        jobs = jobs.filter(level)

    at = []
    if not offset:  # before choosing companies, so others can still be added
        rows = jobs.order_by().values_list('board__name').annotate(n=Count('pk'), rank=Min('board__rank'))
        at = _merged(rows, lambda c: (c['rank'], -c['jobs']), 15)
    names = chosen(params)
    if names:
        jobs = jobs.filter(board__in=list(_boards_named(names).values_list('pk', flat=True)))
    jobs = jobs.annotate(loose=Case(When(named, then=0), default=1, output_field=IntegerField()) if named is not None else Value(0))

    newest = F('posted').desc(nulls_last=True)
    sort = params.get('sort', 'company')
    order = {'new': [newest, 'loose'], 'relevant': ['loose', 'board__rank', newest]}.get(sort, ['board__rank', 'loose', newest])
    ordered = jobs.order_by(*order, 'pk')
    total = jobs.count()
    if sort == 'match' and resume:
        # Scoring reads the whole resume, so only the likeliest jobs are compared.
        likely = list(ordered.exclude(text=None).values_list('pk', flat=True)[:400])
        needs = dict(BoardJobText.objects.filter(pk__in=likely).values_list('pk', 'needs'))
        scores = {pk: match(resume.text, resume.years, needs[pk])['overall'] or -1 for pk in likely}
        likely.sort(key=lambda pk: -scores[pk])
        pks = likely[offset:offset + PAGE]
        if len(pks) < PAGE:
            skip = max(offset - len(likely), 0)
            pks += list(ordered.exclude(pk__in=likely).values_list('pk', flat=True)[skip:skip + PAGE - len(pks)])
    else:
        pks = list(ordered.values_list('pk', flat=True)[offset:offset + PAGE])
    loose = dict(jobs.filter(pk__in=pks).values_list('pk', 'loose'))
    found = BoardJob.objects.select_related('board', 'text').in_bulk(pks)
    return total, [details(found[pk], today, 1 - loose.get(pk, 0) / 2) for pk in pks if pk in found], at


def have(title, company):
    """Whether this job is already in the collection."""
    pks = list(Board.objects.filter(name__iexact=company).values_list('pk', flat=True)[:20])
    return bool(pks) and BoardJob.objects.filter(board__in=pks, title__iexact=title).exists()


HEADINGS = [
    ('benefits', re.compile(r'benefit|perks|what we offer|we offer|compensation|total rewards', re.I)),
    ('requirements', re.compile(r'require|qualif|who you are|you have|you bring|you.ll need|you need|looking for|about you|skills|must.have|experience', re.I)),
    ('duties', re.compile(r'responsib|what you.ll|you will|what you will|the role|day.to.day|your impact|in this role|duties', re.I)),
]


def sections(text):
    """The bullet points under a posting's own headings."""
    parts, current = {'requirements': [], 'duties': [], 'benefits': []}, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(('•', '- ', '* ')):
            point = line.lstrip('•-* ').strip()
            if current and point:
                parts[current].append(point)
        elif line:
            current = next((name for name, p in HEADINGS if p.search(line)), None) if len(line) < 90 else None
    return {k: v[:14 if k != 'benefits' else 10] for k, v in parts.items()}


KINDS = {'full_time': 'Full-time', 'part_time': 'Part-time', 'contract': 'Contract', 'internship': 'Internship'}


def details(job, today, score=1):
    """A job as Find jobs shows it. `partial` means its description still has to be fetched."""
    saved = getattr(job, 'text', None)
    text, days = saved.description if saved else '', (today - job.posted).days if job.posted else None
    # Workday only says "30+ days ago" in its lists.
    ago = '' if days is None else 'today' if days <= 0 else 'yesterday' if days == 1 else (
        f'{days} days ago' if days < 31 else 'over a month ago' if days < 61 else f'{days // 30} months ago')
    return {
        'id': f'{job.board.source}-{job.pk}', 'title': job.title, 'company': job.board.name, 'location': job.location,
        'website': '', 'logo': '', **sections(text), 'arrangement': job.setting, 'seniority': '', 'employees': 0,
        'needs': saved.needs if saved else {'required': [], 'preferred': [], 'years': None, 'degree': None},
        'salary_range': job.pay, 'link': job.url, 'platform': feeds.NAMES.get(job.board.source) or stapply.platform(job.board.slug),
        'tier': {0: 3, 1: 2, 2: 1, 3: None, 4: 0}[job.board.rank], 'description': text, 'employment_type': job.employment_type,
        'type_label': KINDS.get(job.employment_type, ''), 'remote': job.setting == 'remote', 'posted': ago,
        'posted_ts': datetime(job.posted.year, job.posted.month, job.posted.day, tzinfo=timezone.utc).timestamp() if job.posted else 0,
        'score': score, 'partial': not text,
    }
