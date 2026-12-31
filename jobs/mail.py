"""Applications and rejections found in a user's email.

gmail.py fetches the emails that look like one or the other. This reads them with keywords, works out the company and job, and matches them to what is already tracked. The email itself
isn't kept, only what was understood from it.
"""
import re
from datetime import date, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import feeds
from .job_search import same_company
from .models import ApplyClick, Board, BoardJob, JobApplication, MailEvent

OPEN = ['applied', 'screening', 'interview', 'technical']
NO_TITLE = 'Job title not in the email'
BEFORE = timedelta(days=30)  # how long after applying a confirmation can come
SAME = .5  # how alike two titles must be


# ── Reading an email ─────────────────────────────────────────
ROLE = r'(?:position|role|opening|job|opportunity|vacancy|requisition)'
JOBLIKE = re.compile(
    r'\b(?:engineer|engineering|developer|analyst|analytics|scientist|manager|architect|administrator|admin|designer|specialist|consultant|'
    r'associate|assistant|coordinator|director|lead|intern|internship|co-?op|technician|programmer|accountant|researcher|officer|'
    r'representative|advisor|strategist|planner|operator|supervisor|nurse|teacher|recruiter|writer|editor|buyer|auditor|sde|swe|dba|'
    r'apprentice|trainee|fellow|expert|head|president|vp|clerk|driver|agent|attorney|counsel|paralegal|tester|qa)s?\b', re.I)
REJECTED = re.compile(
    r"(?:\bnot|n['’]t)\s+(?:be\s+)?(?:able\s+to\s+)?(?:mov(?:e|ing)|proceed(?:ing)?|go(?:ing)?|progress(?:ing)?|advanc(?:e|ing)|continu(?:e|ing)|tak(?:e|ing))\s+"
    r"(?:you(?:r\s+\w+)?\s+)?(?:forward|ahead|further|with|to\s+the\s+next|on\s+to|in\s+the)"
    r"|(?:decided|chosen|elected|opted)\s+(?:not\s+to|to\s+(?:move|proceed|pursue|continue|go|advance)\s*(?:forward|ahead)?\s*(?:with)?\s*(?:other|another|candidates|applicants|someone))"
    r"|pursu(?:e|ing)\s+(?:other|another)\s+(?:candidate|applicant)|(?:other|another)\s+(?:candidate|applicant)s?\s+(?:who|whose|that|with|for\s+this)"
    r"|(?:not|n['’]t)\s+(?:been\s+|be\s+)?(?:selected|successful|shortlisted|chosen)\b|unsuccessful\s+(?:on\s+this|at\s+this|in\s+your)"
    r"|no\s+longer\s+(?:under\s+consideration|being\s+considered|considering)|unable\s+to\s+(?:offer\s+you|move\s+forward|proceed)"
    r"|(?:position|role|job|requisition)\s+(?:has\s+(?:now\s+)?been|is\s+now|was)\s+(?:filled|closed|cancell?ed)|has\s+been\s+filled"
    r"|not\s+(?:a|the\s+right|the\s+best)\s+(?:match|fit)", re.I)
# "If you are not selected…" and "only those selected will be contacted" are in many confirmations.
UNLESS = re.compile(r"\b(?:if|should|unless|whether|in\s+(?:the\s+)?(?:event|case)|only|once|when|may|might)\b[^.!?]*$", re.I)
APPLIED = re.compile(
    r"thank(?:s|\s+you)\s+(?:so\s+much\s+|very\s+much\s+|again\s+)?for\s+(?:your\s+(?:recent\s+|job\s+)?(?:application|submission)|(?:recently\s+)?(?:applying|submitting))"
    r"|(?:received|receipt\s+of|got)\s+your\s+(?:\w+\s+){0,2}application|application\s+(?:has\s+been\s+|was\s+|is\s+)?(?:successfully\s+)?(?:received|submitted|sent|complete\b)"
    r"|application\s+confirmation|you(?:['’]ve|\s+have)?\s+(?:just\s+|successfully\s+)*applied\s+(?:to|for)|\bapplied\s+(?:to|for)\b|indeed\s+application:"
    r"|we(?:['’]ve|\s+have)\s+received\s+your|thank(?:s|\s+you)\s+for\s+your\s+interest\s+in[^.!?]*(?:position|role|joining|career|opportunit)", re.I)
UNFINISHED = re.compile(r"(?:finish|complete|continue|resume|submit)\s+your\s+(?:\w+\s+)?application|(?:incomplete|unfinished|draft)\s+application|application\s+is\s+(?:incomplete|not\s+complete)", re.I)
NOT_MINE = re.compile(r"job\s+alert|new\s+jobs|jobs?\s+(?:for\s+you|you\s+may)|recommended|are\s+hiring|is\s+hiring|verify\s+your|newsletter", re.I)
OTHER_KIND = re.compile(r"credit\s+card|\bloan|\blease\b|\brental|mortgage|admissions?\b|scholarship|insurance\s+policy|passport|\bvisa\s+application|apartment", re.I)
WORK = re.compile(r"\b(?:position|role|job|recruit\w*|career\w*|hiring|candida\w+|talent|resume|hire)\b", re.I)


def _lines(text):
    """Paragraphs, with the line breaks that mail programs add inside them removed."""
    out = []
    for block in re.split(r'\n\s*\n', text.replace('\r', '')):
        lines = [' '.join(x.split()) for x in block.split('\n')]
        lines = [x for x in lines if x and not re.match(r'(?:https?://\S+|[-=_*–—]{3,})$', x)]
        for i, line in enumerate(lines):
            if out and i and len(lines[i - 1]) > 55 and not re.search(r'[.!?:]$', lines[i - 1]):
                out[-1] += ' ' + line
            else:
                out.append(line)
    return out


def _rejected(text):
    for found in REJECTED.finditer(text):
        before = re.split(r'[.!?]\s', text[max(0, found.start() - 200):found.start()])[-1]
        if not UNLESS.search(before):
            return True
    return False


def kind_of(subject, text):
    """'applied', 'rejected' or None."""
    both = f'{subject}. {text}'
    if NOT_MINE.search(subject) or OTHER_KIND.search(both) and not WORK.search(both):
        return None
    if _rejected(both) and (WORK.search(both) or APPLIED.search(both) or 'application' in both.lower()):
        return 'rejected'
    if UNFINISHED.search(subject) or UNFINISHED.search(text) and not APPLIED.search(both):
        return None
    return 'applied' if APPLIED.search(both) else None


LEAD = (r"(?:appl(?:y|ying|ied)|application|submission|candidacy|consider(?:ed|ation)|interest(?:ed)?|submitted|regarding|resume)\b\s*(?:to|for|in|:|-|–)?\b\s*")
NAME = r"([A-Z0-9][\w&.'’+-]*(?:\s+(?:(?:of|and|the|&)\s+)?[A-Z0-9&][\w&.'’+-]*){0,4})"
END = r"(?=\s+(?:at|with|here|and|has|have|was|were|is|on|in|through|via)\b|\s*[.!,;(|]|\s+[-–—]\s|\s*$)"
TITLES = [re.compile(p, re.I) for p in (
    rf"{LEAD}(?:our|the|a|an)?\s*(?:open\s+)?{ROLE}\s+(?:of|as|for|titled)\s+(?:an?\s+|the\s+)?(.{{3,110}}?){END}",
    rf"{LEAD}(?:our|the|a|an)?\s*(.{{3,110}}?)\s+{ROLE}\b",
    rf"\bthe\s+(.{{3,90}}?)\s+{ROLE}\b",
    rf"{LEAD}(?:our|the|a|an)?\s*(.{{3,110}}?)\s+(?:at|with)\s+(?=[A-Z0-9])",
    r"^(?:indeed\s+application|application\s+(?:received|submitted|confirmation)|(?:job\s+)?(?:title|position|role))\s*[:–—-]\s*(.{3,110}?)\s*$",
    rf"\bapplied\s+(?:to|for)\s+(?:our|the|a|an)?\s*(.{{3,110}}?){END}",
)]
COMPANIES = [re.compile(p) for p in (
    rf"(?i:application\s+(?:was|has\s+been)\s+(?:sent|submitted)\s+to|items\s+were\s+sent\s+to)\s+{NAME}",
    rf"(?i:{ROLE})\s+(?i:at|with)\s+{NAME}",
    rf"(?i:applying|applied|application|interest)\b[^.!?\n]{{0,120}}?\s(?:at|with)\s+{NAME}",
    rf"(?i:applying|applied|application)\s+(?i:to|with|at)\s+{NAME}",
    rf"(?i:interest)\s+in\s+(?i:joining\s+|working\s+(?:at|for|with)\s+|a\s+career\s+(?:at|with)\s+|careers\s+at\s+)?(?:the\s+)?{NAME}",
    rf"(?i:received\s+your\s+application\s+(?:to|at|with))\s+{NAME}",
)]
SYSTEMS = {'greenhouse', 'greenhouse-mail', 'lever', 'hire', 'ashbyhq', 'ashby', 'myworkday', 'myworkdayjobs', 'workday', 'icims', 'smartrecruiters', 'jobvite',
           'workablemail', 'workable', 'successfactors', 'oraclecloud', 'oracle', 'taleo', 'brassring', 'avature', 'linkedin', 'indeed', 'indeedemail', 'ziprecruiter',
           'glassdoor', 'dice', 'handshake', 'joinhandshake', 'gmail', 'outlook', 'yahoo', 'hotmail', 'bamboohr', 'breezy', 'breezy-mail', 'jazzhr', 'applytojob', 'rippling',
           'recruitee', 'teamtailor', 'teamtailor-mail', 'personio', 'pinpointhq', 'paylocity', 'adp', 'ukg', 'ultipro', 'dayforce', 'phenompeople', 'phenom', 'eightfold',
           'gem', 'wellfound', 'amazonses', 'sendgrid', 'mailgun', 'notifications', 'trakstar', 'hirevue', 'paycomonline', 'paycom', 'paycor', 'monster', 'careerbuilder'}
SENDER_WORDS = re.compile(
    r"\b(?:careers?|recruit(?:ing|ment|er|ers)?|talent(?:\s+acquisition)?|acquisition|hiring|hr|human\s+resources|people|team|jobs?|staffing|no-?\s?reply|do\s?not\s?reply|"
    r"notifications?|applications?|applicant\s+tracking|opportunit(?:y|ies)|candidate\s+(?:experience|care|support)|candidates?|support|via|system|at|the|from|workday|icims|greenhouse|lever|ashby)\b", re.I)


def _tidy_title(text):
    text = re.sub(r'\s*[(\[#-]*\s*(?:job\s+)?(?:id|req(?:uisition)?|ref(?:erence)?)?[\s:#.-]*[A-Z]{0,4}[-_]?\d{4,}[\w-]*\s*[)\]]?', ' ', text, flags=re.I)
    text = re.sub(r'^(?:the|our|a|an|open|for|to)\s+', '', ' '.join(text.split()).strip(' "\'“”‘’*:,-–—|'), flags=re.I)
    return text.strip(' "\'“”‘’*:,-–—|')[:200]


def _tidy_company(text):
    text = re.split(r'\s+(?:We|Our|Your|Thank|Thanks|This|The|If|Unfortunately|You|I|After|While)\b|[.!?]\s', text.strip())[0]
    return re.sub(r"(?:['’]s)$", '', text.strip(' .,!-–—"\'“”’')).strip()[:200]


def _from_sender(sender):
    """Company names suggested by who sent it: 'Tesla Careers <x@tesla.com>', '<nvidia@myworkday.com>'."""
    found = re.match(r'\s*(?:"?([^"<]*?)"?\s*<)?\s*([^<>\s@]+)@([^<>\s]+?)>?\s*$', sender or '')
    if not found:
        return []
    shown, box, host = found[1] or '', found[2], found[3]
    out, parts = [], host.lower().split('.')
    main = parts[-3] if len(parts) > 2 and len(parts[-1]) == 2 and len(parts[-2]) <= 3 else parts[-2] if len(parts) > 1 else parts[0]
    shown = ' '.join(SENDER_WORDS.sub(' ', shown.replace('@', ' ')).split()).strip(' -|,.&:')
    if shown and shown.lower().replace(' ', '') not in SYSTEMS:
        out.append(shown)
    if main not in SYSTEMS:
        # A person's name is a poor guess, so the address goes first unless they agree.
        close = re.sub(r'\W', '', out[0].lower()) if out else ''
        out.insert(1 if close and (close in main or main in close) else 0, main.title())
    elif main.startswith('myworkday') and box.isalnum():
        out.append(box.title())
    return out


def read(subject, sender, text):
    """{'kind', 'title', 'companies'}, or None if it isn't about an application. Companies are guesses, best first."""
    subject = ' '.join((subject or '').split())[:300]
    text = (text or '')[:20000]
    if re.search(r'<(?:html|body|div|p|br|table)\b', text, re.I):
        text = feeds.plain(re.sub(r'(?is)<(style|script|head)\b.*?</\1>', ' ', text))
    text = re.split(r'\n\s*(?:On .{5,80} wrote:|-{2,}\s*(?:Original|Forwarded) message)', text)[0]
    lines = _lines(text)[:60]
    kind = kind_of(subject, ' '.join(lines))
    if not kind:
        return None
    companies = []
    for part in [subject, *lines]:
        for pattern in COMPANIES:
            companies += [c for c in map(_tidy_company, pattern.findall(part)) if len(c) > 1 and not JOBLIKE.search(c)]
    if subject == subject.lower():  # typed by hand, without capitals
        companies += [c.title() for c in re.findall(r'\bat\s+([\w&.-]+(?:\s[\w&.-]+)?)\s*$', subject)]
    sent = _from_sender(sender)
    # A name in the text that agrees with the sender is the surest.
    companies = [c for c in companies if any(same_company(c, s) for s in sent)] + companies + sent
    companies = list(dict.fromkeys(c for c in companies if c.lower() not in SYSTEMS or c in sent))[:8]
    # Whether it surely answers an application, and not just mentions one.
    sure = bool(APPLIED.search(' '.join([subject, *lines])) or re.search(r'\byour\s+(?:\w+\s+)?(?:application|candidacy)\b', ' '.join([subject, *lines]), re.I))
    return {'kind': kind, 'title': _title(subject, lines, companies), 'companies': companies, 'sure': sure}


def _title(subject, lines, companies):
    def good(title):
        return (title and len(title) > 2 and JOBLIKE.search(title) and len(title.split()) <= 14
                and not re.search(r'\b(?:your|you|we|our|us|application|apply|applying|thank|interest)\b', title, re.I)
                and not any(title.lower() == c.lower() for c in companies))
    for part in [subject, *lines]:
        for pattern in TITLES:
            for found in pattern.finditer(part):
                title = _tidy_title(found[1])
                if good(title):
                    return title
    # LinkedIn and others give the title on a line of its own, above the company.
    for line, after in zip(lines, lines[1:]):
        if any(after.lower().startswith(c.lower()) for c in companies) and good(_tidy_title(line)):
            return _tidy_title(line)
    return ''


# ── Matching ─────────────────────────────────────────────────
WORDS = {'sr': 'senior', 'jr': 'junior', 'ii': '2', 'iii': '3', 'iv': '4', 'i': '1', 'swe': 'software engineer', 'bi': 'business intelligence',
         'ml': 'machine learning', 'developer': 'engineer'}


def _words(title):
    words = re.findall(r'[a-z0-9+#]+', title.lower())
    return set(' '.join(WORDS.get(w, w) for w in words).split()) - {'the', 'a', 'of', 'and', 'for', 'in', 'remote', 'hybrid', 'us', 'usa', '1'}


def alike(a, b):
    """0 to 1. "Data Engineer" and "Data Analyst" are .33."""
    a, b = _words(a), _words(b)
    return len(a & b) / len(a | b) if a and b else 0


def _best(title, options, name=lambda o: o.job_title):
    """The option whose title is most like this one, or None if none is or two are equally so."""
    ranked = sorted(((alike(title, name(o)), i, o) for i, o in enumerate(options)), key=lambda x: (-x[0], x[1]))
    if not ranked or ranked[0][0] < SAME:
        return None
    if len(ranked) > 1 and ranked[1][0] == ranked[0][0] and _words(name(ranked[1][2])) != _words(name(ranked[0][2])):
        return None
    return ranked[0][2]


def _inside(title, apps):
    """The one application whose title has all the same words and more, or fewer: "Data Analyst" and "Data Analyst, Growth Team"."""
    words = _words(title)
    found = [a for a in apps if len(words & _words(a.job_title)) >= 2 and (words <= _words(a.job_title) or _words(a.job_title) <= words)]
    return found[0] if len(found) == 1 else None


def _at(companies, rows, name=lambda r: r.company):
    """(the company guess that fits something, those rows)."""
    for company in companies:
        found = [r for r in rows if same_company(company, name(r))]
        if found:
            return company, found
    return '', []


def _listing(companies, title):
    """The one collected job this must be, if there is exactly one."""
    if not title:
        return None
    for company in companies:
        first = re.split(r'\W+', company)[0]
        boards = [b.pk for b in Board.objects.filter(name__istartswith=first)[:300] if same_company(company, b.name)] if len(first) > 1 else []
        if boards:
            jobs = [j for j in BoardJob.objects.filter(board__in=boards).only('title', 'pk')[:20000] if alike(title, j.title) >= .99]
            return BoardJob.objects.select_related('board').get(pk=jobs[0].pk) if len(jobs) == 1 else None
    return None


def _filled(job):
    text = getattr(job, 'text', None)
    return {'job_title': job.title, 'company': job.board.name, 'location': job.location[:200], 'salary_range': job.pay, 'employment_type': job.employment_type,
            'job_link': job.url[:1000], 'description': text.description if text and text.packed else ''}


def _add(user, companies, title, day):
    """A new application from an email, filled in from the job that was opened or the collection."""
    # Someone who pressed Apply on a job there in the last few days was almost certainly applying for that one.
    clicks = list(ApplyClick.objects.filter(user=user, clicked_at__date__gte=day - timedelta(days=3), clicked_at__date__lte=day + timedelta(days=1)))
    company, clicks = _at(companies, clicks)
    latest = {c.job_title.lower(): c for c in sorted(clicks, key=lambda c: c.clicked_at)}
    click = _best(title, list(latest.values())) if title else next(iter(latest.values())) if len(latest) == 1 else None
    if click:
        fields = {f: getattr(click, f) for f in ('job_title', 'company', 'location', 'salary_range', 'employment_type', 'job_link')}
    elif job := _listing(companies, title):
        fields = _filled(job)
    else:
        known = next((b for c in companies for b in Board.objects.filter(name__iexact=c).values_list('name', flat=True)[:1]), '')
        fields = {'job_title': title or NO_TITLE, 'company': company or known or companies[0]}
    return JobApplication.objects.create(user=user, applied_date=day, from_email=True, title_missing=fields['job_title'] == NO_TITLE, **fields)


def _already(user, companies, title, day):
    """The application this rejection repeats, as some companies send two."""
    lately = MailEvent.objects.filter(user=user, kind='rejected', application__status='rejected', day__gte=day - BEFORE, day__lte=day + BEFORE)
    _, apps = _at(companies, list({e.application_id: e.application for e in lately.select_related('application')}.values()))
    return _best(title, apps) or _inside(title, apps) if title else apps[0] if apps else None


@transaction.atomic
def receive(user, message, today=None):
    """Act on one email. Returns the event, or None if it was seen before or isn't about an application."""
    number = str(message.get('id') or '')[:200]
    if not number or MailEvent.objects.filter(user=user, message_id=number).exists():
        return None
    try:
        day = min(date.fromisoformat(str(message.get('day'))[:10]), (today or timezone.localdate()) + timedelta(days=1))
    except ValueError:
        day = today or timezone.localdate()
    found = read(str(message.get('subject') or ''), str(message.get('from') or ''), str(message.get('text') or ''))
    if not found:
        return None
    title, companies = found['title'], found['companies']
    event = MailEvent(user=user, message_id=number, kind=found['kind'], title=title, day=day)
    apps = list(JobApplication.objects.filter(user=user, applied_date__lte=day + timedelta(days=1)).order_by('-applied_date', '-pk'))
    if found['kind'] == 'applied':
        company, there = _at(companies, [a for a in apps if a.applied_date >= day - BEFORE and a.status in OPEN])
        recent = [a for a in there if a.applied_date >= day - timedelta(days=3)]
        # A second email about the same job often names it less fully than the first, or not at all.
        app = (_best(title, there) or next((a for a in recent if a.title_missing), None)) if title else recent[0] if recent else None
        if not companies and title:  # some only name the job
            app = _best(title, [a for a in apps if a.applied_date >= day - timedelta(days=3) and a.status in OPEN])
        if app:
            if app.title_missing and title:
                app.job_title, app.title_missing = title, False
                app.save(update_fields=['job_title', 'title_missing', 'updated_at'])
            event.result = 'confirmed'
        elif not companies:
            event.result = 'unmatched'
        else:
            app, event.result = _add(user, companies, title, day), 'added'
    else:
        company, there = _at(companies, [a for a in apps if a.status in OPEN])
        app = (_best(title, there) or _inside(title, there) or next((a for a in there if a.title_missing), None)) if title else there[0] if len(there) == 1 else None
        if app and not title and _already(user, companies, '', day):
            app, there = None, []
        if app:
            event.result, event.previous_status = 'rejected', app.status
            app.status = 'rejected'
            app.save(update_fields=['status', 'updated_at'])
        elif app := _already(user, companies, title, day):
            event.result = 'confirmed'
        else:
            event.result = 'choose' if there and not title else 'unmatched'
    event.application = app
    event.company = (app.company if app else company or next(iter(companies), ''))[:200]
    if event.kind == 'rejected' and event.result == 'unmatched' and event.company and (title or found['sure']):
        add_rejected(event)
    event.save()
    return event


def options(event):
    """The applications a rejection could be about."""
    apps = JobApplication.objects.filter(user=event.user, status__in=OPEN).order_by('-applied_date', '-pk')
    return [a for a in apps if same_company(event.company, a.company)]


@transaction.atomic
def choose(event, app):
    event.application, event.result, event.previous_status = app, 'rejected', app.status
    event.save()
    app.status = 'rejected'
    app.save(update_fields=['status', 'updated_at'])


@transaction.atomic
def add_rejected(event):
    """Track an application that was only found out about from its rejection. When it was sent isn't known."""
    job = _listing([event.company], event.title)
    fields = _filled(job) if job else {'job_title': event.title or NO_TITLE, 'company': event.company}
    event.application = JobApplication.objects.create(user=event.user, applied_date=event.day, status='rejected', from_email=True,
                                                      title_missing=not event.title, **fields)
    event.result = 'added'
    event.save()


def before(user, day):
    """What was done because of emails from before this day."""
    bare = Q(application__from_email=True) & (Q(application__resume='') | Q(application__resume=None))
    return MailEvent.objects.filter(user=user, day__lt=day, application__isnull=False).filter(Q(result='rejected') | Q(result='added') & bare)


def settle(user, first_day):
    """Add the rejections that name a job but were left as questions before, and drop questions about older emails."""
    MailEvent.objects.filter(user=user, day__lt=first_day, result__in=['choose', 'unmatched']).update(result='undone')
    for event in MailEvent.objects.filter(user=user, kind='rejected', result__in=['choose', 'unmatched']).exclude(company='').exclude(title=''):
        there = options(event)
        app = _best(event.title, there) or _inside(event.title, there)
        if app:
            choose(event, app)
        elif app := _already(user, [event.company], event.title, event.day):
            event.application, event.result = app, 'confirmed'
            event.save()
        else:
            add_rejected(event)


@transaction.atomic
def undo(event):
    app = event.application
    if event.result == 'added' and app and app.from_email and not app.resume:
        event.application = None
        event.result = 'undone'
        event.save()
        app.delete()
    elif event.result == 'rejected' and app:
        if app.status == 'rejected':
            app.status = event.previous_status or 'applied'
            app.save(update_fields=['status', 'updated_at'])
        event.result = 'undone'
        event.save()


# ── Merging ──────────────────────────────────────────────────
def merge(app):
    """If email already added this application, make the two one. Called after someone tracks a job themselves.

    Theirs is kept, as it has the resume and details, and takes anything the other one learnt."""
    others = [a for a in JobApplication.objects.filter(
        user=app.user, from_email=True, applied_date__gte=app.applied_date - BEFORE, applied_date__lte=app.applied_date + BEFORE).exclude(pk=app.pk)
        if same_company(a.company, app.company)]
    same = [a for a in others if a.job_link and a.job_link == app.job_link]
    other = same[0] if same else _best(app.job_title, [a for a in others if not a.title_missing])
    if not other:
        near = [a for a in others if a.title_missing and abs((a.applied_date - app.applied_date).days) <= 3]
        other = near[0] if near else None
    if not other:
        return app
    with transaction.atomic():
        if app.status == 'applied':
            app.status = other.status
        app.applied_date = min(app.applied_date, other.applied_date)
        app.notes = '\n\n'.join(filter(None, [app.notes, other.notes])) or None
        if not app.resume and other.resume:
            app.resume = other.resume.name
        for field in ('location', 'salary_range', 'employment_type', 'job_link', 'description'):
            if not getattr(app, field):
                setattr(app, field, getattr(other, field))
        app.save()
        MailEvent.objects.filter(application=other).update(application=app)
        MailEvent.objects.filter(application=app, result='added').update(result='confirmed')
        other.delete()
    return app
