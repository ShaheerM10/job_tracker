"""Read a resume, and score it against what a job asks for."""
import io
import re
import zipfile
from datetime import date
from xml.etree import ElementTree

from pypdf import PdfReader

MAX_BYTES = 5 * 1024 * 1024
MAX_CHARS = 60_000


class ResumeError(Exception):
    """Carries a message that is safe to show the user."""


# ── Reading the file ─────────────────────────────────────────
def _docx_text(data):
    w = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        info = z.getinfo('word/document.xml')
        if info.file_size > 20 * 1024 * 1024:
            raise ResumeError('That file is too large to read.')
        root = ElementTree.fromstring(z.read(info))
    lines = []
    for p in root.iter(w + 'p'):
        parts = {w + 't': lambda n: n.text or '', w + 'tab': lambda n: ' ', w + 'br': lambda n: '\n'}
        lines.append(''.join(parts[n.tag](n) for n in p.iter() if n.tag in parts))
    return '\n'.join(lines)


def extract_text(name, data):
    ext = name.lower().rsplit('.', 1)[-1]
    if len(data) > MAX_BYTES:
        raise ResumeError('Use a file under 5 MB.')
    if ext not in ('pdf', 'docx', 'txt'):
        raise ResumeError('Use a PDF, DOCX or TXT file.')
    try:
        if ext == 'pdf':
            text = '\n'.join(p.extract_text() or '' for p in PdfReader(io.BytesIO(data)).pages[:20])
        elif ext == 'docx':
            text = _docx_text(data)
        else:
            text = data.decode('utf-8', 'replace')
    except ResumeError:
        raise
    except Exception:  # damaged and password-protected files fail in many ways
        raise ResumeError('Could not read that file. Try exporting it as a new PDF.')
    text = text.replace('\x00', '').strip()[:MAX_CHARS]
    if len(text) < 100:
        raise ResumeError('No text found. Scanned resumes cannot be read; use a PDF or DOCX with selectable text.')
    return text


# ── Skills ───────────────────────────────────────────────────
# Skills looked for in job descriptions. "a|b" means either wording counts.
SKILLS = [s.strip() for s in '''
Python; Java; JavaScript|JS; TypeScript|TS; C++; C#|C sharp; Golang; Ruby; PHP; Swift; Kotlin; Scala; Rust; MATLAB; Perl; Bash|shell scripting
HTML|HTML5; CSS|CSS3; React|React.js|ReactJS; React Native; Angular|AngularJS; Vue|Vue.js; Next.js|NextJS; Node.js|NodeJS|Node; Express.js|ExpressJS; Django; Flask; FastAPI; Spring Boot|Spring; .NET|ASP.NET|dotnet; Ruby on Rails|Rails; Laravel; jQuery; GraphQL; REST API|RESTful API|REST; microservices|microservice; Flutter; Android; iOS
SQL; NoSQL; PostgreSQL|Postgres; MySQL; MongoDB; Redis; Oracle; SQL Server|MSSQL|T-SQL; SQLite; DynamoDB; Cassandra; Elasticsearch; Snowflake; BigQuery; Redshift; Databricks
AWS|Amazon Web Services; Azure; GCP|Google Cloud|Google Cloud Platform; Docker; Kubernetes|K8s; Terraform; Ansible; Jenkins; CI/CD|continuous integration; Linux|Unix; Git|GitHub|GitLab; Helm; Prometheus; Grafana; Datadog; CloudFormation; Kafka; RabbitMQ; serverless
data analysis|data analytics; data visualization; data modeling; data warehouse|data warehousing; data pipeline|data pipelines; ETL|ELT; Excel; Power BI|PowerBI; Tableau; Looker; dbt; Airflow; Spark|PySpark; Hadoop; Pandas; NumPy; statistics|statistical analysis; A/B testing|AB testing; forecasting; SAS; SPSS; Alteryx; Power Query; DAX; VBA
machine learning|ML; deep learning; NLP|natural language processing; computer vision; TensorFlow; PyTorch; scikit-learn|sklearn; Keras; LLM|LLMs|large language models; generative AI|GenAI; RAG|retrieval-augmented generation; LangChain; MLOps; Hugging Face; prompt engineering; OpenAI
cybersecurity|cyber security|information security; SIEM; Splunk; penetration testing|pentesting; vulnerability management; incident response; IAM|identity and access management; NIST; ISO 27001; SOC 2; firewall|firewalls; OWASP
Active Directory; Windows Server; ServiceNow; troubleshooting; ITIL; VMware; TCP/IP; VPN; Office 365|Microsoft 365|M365; Intune; networking; technical support
agile; scrum; Kanban; Jira; Confluence; product roadmap|roadmap|roadmaps; user stories; stakeholder management; project management; program management; PMP; market research; go-to-market|GTM; requirements gathering; user research; unit testing; test automation; Selenium; Cypress; QA|quality assurance
Figma; Sketch; Adobe XD; Photoshop; Illustrator; InDesign; wireframing|wireframes; prototyping|prototypes; design systems|design system; usability testing; interaction design; accessibility|WCAG; After Effects
SEO|search engine optimization; SEM; Google Analytics|GA4; Google Ads|AdWords; content marketing; social media; email marketing; copywriting; HubSpot; Marketo; Mailchimp; marketing automation; brand strategy; campaign management; paid media
Salesforce; CRM; lead generation; cold calling; account management; business development; negotiation; B2B; pipeline management; quota; customer success; customer service
GAAP; IFRS; financial modeling; financial analysis; financial reporting; accounts payable; accounts receivable; general ledger; reconciliation|reconciliations; budgeting; auditing|audit; QuickBooks; NetSuite; SAP; tax preparation; CPA; CFA; valuation; month-end close; payroll
recruiting|talent acquisition; onboarding; employee relations; HRIS; Workday; benefits administration; performance management; SHRM; labor law|employment law
patient care; EHR|EMR|electronic health records; Epic; HIPAA; CPR; BLS; ACLS; medical terminology; medication administration; vital signs; phlebotomy; triage; ICD-10; medical billing
lesson planning|lesson plans; classroom management; curriculum development|curriculum; IEP; special education; ESL
AutoCAD; SolidWorks; Revit; CATIA; ANSYS; GD&T; CAD; FEA|finite element analysis; HVAC; PLC; lean manufacturing; Six Sigma; Civil 3D
'''.replace('\n', ';').split(';') if s.strip()]

# Ordinary words when lower-case ("excel at", "go to"), so match these exactly as written.
EXACT_CASE = {'C', 'R', 'Go', 'Excel', 'Swift', 'Rust', 'Spark', 'Epic', 'Sketch', 'Node', 'Spring', 'Rails',
              'REST', 'RAG', 'ML', 'TS', 'Express', 'Flask', 'Oracle', 'Looker', 'BLS', 'SAS', 'React', 'Workday'}
ALIASES = {a.lower(): s.split('|') for s in SKILLS for a in s.split('|')}
ALIASES['go'] = ['Go', 'Golang']


def _finder(term):
    end = r'(?![\w&+#])' if len(term) == 1 else r'(?!\w)'
    if term in ('Excel', 'Go'):  # not "Excel at teamwork" or "Go to our site"
        end += r'(?!\s+(?:at|in|to|above|beyond)\b)'
    return re.compile(rf'(?<!\w){re.escape(term)}{end}', 0 if term in EXACT_CASE else re.I)


def _wordings(skill):
    """Every way a skill might be written, given one of them."""
    skill = re.sub(r'\s*\(.*?\)', '', skill).strip()
    single = skill[:-1] if len(skill) > 4 and skill.endswith('s') and not skill.endswith('ss') else skill
    for s in (skill, single):
        if s.lower() in ALIASES:
            return ALIASES[s.lower()]
    return [skill] if single == skill else [skill, single]


SKILL_FINDERS = [(s.split('|')[0], [(a.lower(), _finder(a)) for a in s.split('|')]) for s in SKILLS]


# ── What the job asks for ────────────────────────────────────
YEARS = re.compile(
    r'(?<![\d$.,-])(\d{1,2})\s*(?:\+|(?:-|–|to)\s*\d{1,2}\+?)?\s*(?:years?|yrs?)\b[^.\n]{0,60}?\bexperience', re.I)
DEGREES = [  # lowest first
    (1, 'High school', re.compile(r'high school|\bGED\b', re.I)),
    (2, 'Associate', re.compile(r"\bassociate'?s?’?s? degree|\bassociate of", re.I)),
    (3, 'Bachelor', re.compile(r"\b(?i:bachelor|undergraduate degree|b\.?\s?tech\b)|\bB\.?S\.?c?\.?(?=[\s,/]|$)|\bB\.A\.|\bBA\b|\bBBA\b|\bB\.?E\.(?=\s)")),
    (4, 'Master', re.compile(r"\b(?i:master['’]?s (?:degree|in|of|program)|master of|m\.?\s?tech\b)|\bMBA\b|\bM\.S\.|\bMSc\b|\bMS (?:in|degree)\b")),
    (5, 'Doctorate', re.compile(r"\b(?i:ph\.?\s?d|doctorate|doctoral)\b")),
]
LEVEL_RANK = {'high_school': 1, 'high school': 1, 'associate': 2, 'bachelor': 3, 'master': 4,
              'phd': 5, 'doctorate': 5, 'doctoral': 5}


def job_needs(job):
    """Pull requirements out of a raw JSearch job: {'required', 'preferred', 'years', 'degree'}."""
    highlights = job.get('job_highlights') or {}
    text = '\n'.join([job.get('job_title') or '', job.get('job_description') or '',
                      *(str(q) for q in highlights.get('Qualifications') or [] if q)])

    required, preferred, seen = [], [], set()

    def add(target, skill):
        key = _wordings(skill)[0].lower()
        if skill and key not in seen and len(skill) <= 60:
            seen.add(key)
            target.append(skill)
    for skill in job.get('preferred_technologies') or []:
        add(preferred, str(skill).strip())
    # Something listed as both is required.
    for skill in job.get('required_technologies') or []:
        skill = str(skill).strip()
        key = _wordings(skill)[0].lower()
        if key in seen:
            preferred = [p for p in preferred if _wordings(p)[0].lower() != key]
            seen.discard(key)
        add(required, skill)
    lower = text.lower()
    for name, finders in SKILL_FINDERS:
        if any(word in lower and f.search(text) for word, f in finders):
            add(required, name)

    years = job.get('required_experience_years')
    if not isinstance(years, (int, float)):
        found = [int(y) for y in YEARS.findall(text) if int(y) <= 20]
        years = max(found) if found else None

    level = (job.get('education_required') or {}).get('level') if isinstance(job.get('education_required'), dict) else None
    degree = LEVEL_RANK.get(str(level or '').lower())
    if degree is None and not level:
        degree = next((rank for rank, _, pattern in DEGREES if pattern.search(text)), None)
    return {'required': required[:30], 'preferred': preferred[:15], 'years': years, 'degree': degree}


# ── What the resume offers ───────────────────────────────────
MONTHS = {m: i for i, m in enumerate('jan feb mar apr may jun jul aug sep oct nov dec'.split(), 1)}
_WHEN = r'(?:(?P<{0}m>[A-Za-z]{{3,9}})\.?,?\s+|(?P<{0}n>\d{{1,2}})\s*/\s*)?(?P<{0}y>(?:19|20)\d\d)'
RANGE = re.compile(_WHEN.format('a') + r'\s*(?:-|–|—|\bto\b)\s*(?:' + _WHEN.format('b') +
                   r'|(?P<now>present|current|now|today))', re.I)
WORK_HEADING = re.compile(r'^\W*(?:(?:work|professional|relevant|employment|industry|career|internship)\s+)*'
                          r'(?:experience|history|employment)s?\W*$', re.I)
OTHER_HEADING = re.compile(r'^\W*(?:education|academic|(?:technical |key |core )?skills|(?:\w+ )?projects?|certifications?|'
                           r'awards?|honou?rs|publications?|volunteer\w*|languages|interests|summary|references|'
                           r'activities|leadership|courses?work|training)(?:\s*(?:&|and|,)\s*[\w ]+)?\W*$', re.I)


def estimate_years(text, today=None):
    """Years of work, from the dates in the work section. None when it can't tell."""
    today = today or date.today()
    in_work, months = False, set()
    for line in text.splitlines():
        if WORK_HEADING.match(line):
            in_work = True
        elif OTHER_HEADING.match(line):
            in_work = False
        if not in_work:
            continue
        for m in RANGE.finditer(line):
            def month(side, default):
                if m[side + 'n']:
                    return min(max(int(m[side + 'n']), 1), 12)
                return MONTHS.get((m[side + 'm'] or '')[:3].lower(), default)
            start = int(m['ay']) * 12 + month('a', 1) - 1
            if m['now']:
                end = today.year * 12 + today.month
            else:
                named = m['bm'] or m['bn']
                end = int(m['by']) * 12 + (month('b', 1) if named else 0)
            # A set of months, so overlapping jobs aren't counted twice.
            months.update(range(start, min(end, today.year * 12 + today.month)))
    if months:
        return round(len(months) / 12, 1)
    stated = [int(y) for y in YEARS.findall(text) if int(y) <= 40]
    return float(max(stated)) if stated else None


def highest_degree(text):
    return max((rank for rank, _, pattern in DEGREES if pattern.search(text)), default=0)


# ── Scoring ──────────────────────────────────────────────────
def skills(text):
    """The skills Trackr finds in a resume."""
    return [name for name, finders in SKILL_FINDERS if any(f.search(text) for _, f in finders)]


def match(text, years, needs):
    """Compare a resume with job_needs(). Scores are 0-100, or None when the job doesn't say."""
    def has(skill):
        return any(_finder(w).search(text) for w in _wordings(skill))
    required, preferred = needs.get('required') or [], needs.get('preferred') or []
    found = {s for s in [*required, *preferred] if has(s)}

    # Nice-to-have skills count half.
    total = len(required) + len(preferred) / 2
    keyword = None
    if total:
        keyword = round(100 * (sum(s in found for s in required) + sum(s in found for s in preferred) / 2) / total)

    wanted = needs.get('years')
    experience = None
    if wanted is not None and years is not None:
        experience = 100 if wanted <= 0 else round(100 * min(1, years / wanted))

    degree = needs.get('degree')
    education = None
    if degree:
        gap = degree - highest_degree(text)
        education = 100 if gap <= 0 else 50 if gap == 1 else 0

    overall = None
    if keyword is not None:  # without skills to compare, a total would mean little
        parts = [(keyword, 60), (experience, 25), (education, 15)]
        parts = [(s, w) for s, w in parts if s is not None]
        # Years and a degree in another field are worth less, so they count in full only when the skills fit.
        worth = .3 + .7 * keyword / 100
        total = keyword * 60 + sum(s * w * worth for s, w in parts[1:])
        overall = round(total / sum(w for _, w in parts))
    return {
        'overall': overall, 'keyword': keyword, 'experience': experience, 'education': education,
        'matched': [s for s in [*required, *preferred] if s in found],
        'missing': [s for s in [*required, *preferred] if s not in found],
        'years_wanted': wanted,
        'degree_wanted': next((n for rank, n, _ in DEGREES if rank == degree), None),
    }
