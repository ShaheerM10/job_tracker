"""Work out where a job's apply links lead, and keep the ones that reach the employer."""
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

# Hiring systems companies run their own career pages on.
PLATFORMS = {
    'greenhouse.io': 'Greenhouse', 'lever.co': 'Lever', 'ashbyhq.com': 'Ashby',
    'myworkdayjobs.com': 'Workday', 'myworkdaysite.com': 'Workday', 'workday.com': 'Workday',
    'icims.com': 'iCIMS', 'smartrecruiters.com': 'SmartRecruiters', 'workable.com': 'Workable',
    'jobvite.com': 'Jobvite', 'bamboohr.com': 'BambooHR', 'breezy.hr': 'Breezy HR',
    'recruitee.com': 'Recruitee', 'teamtailor.com': 'Teamtailor', 'personio.com': 'Personio',
    'personio.de': 'Personio', 'successfactors.com': 'SAP SuccessFactors', 'successfactors.eu': 'SAP SuccessFactors',
    'sapsf.com': 'SAP SuccessFactors', 'taleo.net': 'Oracle Taleo', 'oraclecloud.com': 'Oracle',
    'ultipro.com': 'UKG', 'ukg.net': 'UKG', 'adp.com': 'ADP', 'paylocity.com': 'Paylocity',
    'paycomonline.net': 'Paycom', 'dayforcehcm.com': 'Dayforce', 'rippling.com': 'Rippling',
    'applytojob.com': 'JazzHR', 'pinpointhq.com': 'Pinpoint', 'eightfold.ai': 'Eightfold',
    'avature.net': 'Avature', 'gem.com': 'Gem', 'comeet.com': 'Comeet', 'csod.com': 'Cornerstone',
    'brassring.com': 'BrassRing', 'applicantpro.com': 'ApplicantPro', 'polymer.co': 'Polymer',
    'governmentjobs.com': 'NEOGOV', 'usajobs.gov': 'USAJOBS',
}
# Other job boards, never shown even when the "employer" is the board itself.
BOARDS = {
    'indeed.com', 'glassdoor.com', 'ziprecruiter.com', 'monster.com', 'dice.com', 'simplyhired.com',
    'careerbuilder.com', 'talent.com', 'jooble.org', 'adzuna.com', 'jobgether.com', 'lensa.com', 'bebee.com',
    'jobleads.com', 'jobrapido.com', 'builtin.com', 'themuse.com', 'wellfound.com', 'remoteok.com',
    'weworkremotely.com', 'jobright.ai', 'whatjobs.com', 'learn4good.com', 'salary.com', 'snagajob.com',
    'flexjobs.com', 'theladders.com', 'recruit.net', 'jobilize.com', 'jora.com', 'grabjobs.co', 'startup.jobs',
    'remotive.com', 'careerjet.com', 'jobmesh.io', 'talents.vaia.com', 'jobtoday.com', 'nexxt.com',
    'energyjobline.com', 'efinancialcareers.com', 'jobot.com', 'cybercoders.com', 'simplify.jobs', 'hiring.cafe',
    'himalayas.app', 'virtualvocations.com', 'clearancejobs.com', 'ladders.com', 'trabajo.org', 'jobs.google.com',
}


def _host(url):
    try:
        return (urlparse(url or '').hostname or '').lower().removeprefix('www.')
    except ValueError:
        return ''


def _under(host, domains):
    """The listed domain this host is, or is a subdomain of."""
    parts = host.split('.')
    return next((d for d in ('.'.join(parts[i:]) for i in range(len(parts) - 1)) if d in domains), None)


def clean_link(url):
    """Drop tracking tags, so the same job always has the same link."""
    url = str(url or '').strip()
    try:
        parts = urlparse(url)
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not k.lower().startswith('utm_')]
    except ValueError:
        return url
    return urlunparse(parts._replace(query=urlencode(query))) if 'utm_' in parts.query.lower() else url


def platform(url, company='', website='', direct=False):
    """'Greenhouse', 'Company site', 'LinkedIn'..., or '' for another job board or a bad link."""
    host = _host(url)
    if not re.match(r'https?://', url or '', re.I) or not host or len(url) > 1000 or _under(host, BOARDS):
        return ''
    if _under(host, {'linkedin.com'}):
        return 'LinkedIn'
    known = _under(host, PLATFORMS)
    if known:
        return PLATFORMS[known]
    site = _host(website)
    name = re.sub(r'[^a-z0-9]', '', company.lower())
    if direct or (site and _under(host, {site})) or (len(name) >= 4 and name in re.sub(r'[^a-z0-9]', '', host)):
        return 'Company site'
    return ''


def board_name(job):
    """The site behind a job that was left out, such as 'indeed.com'."""
    return '.'.join(_host(job.get('job_apply_link')).split('.')[-2:])


def best_link(job):
    """(link, platform) for a raw JSearch job. The employer's own page beats LinkedIn; nothing else counts."""
    company, website = job.get('employer_name') or '', job.get('employer_website') or ''
    options = [(job.get('job_apply_link'), job.get('job_apply_is_direct'))]
    options += [(o.get('apply_link'), o.get('is_direct')) for o in job.get('apply_options') or [] if isinstance(o, dict)]
    linkedin = ('', '')
    for url, direct in options:
        name = platform(url, company, website, direct is True)
        if name == 'LinkedIn':
            linkedin = linkedin if linkedin[0] else (clean_link(url), name)
        elif name:
            return clean_link(url), name
    return linkedin
