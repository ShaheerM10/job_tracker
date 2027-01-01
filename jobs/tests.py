import io
import json
import shutil
import tempfile
import zipfile
import queue
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock, patch

import requests
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse

from . import boards, company_size, feeds, gmail, job_search, logos, mail, resume_match, site_icon, stapply, views
from .apply_links import best_link, platform
from .companies import tier
from .places import countries_in
from .models import AuthToken, Board, BoardJob, FileRead, JobApplication, Logo, MailConnection, MailEvent, Profile, ProfileItem, Resume, SavedJob, TailoredResume

JOB = {
    'job_id': '1', 'job_title': 'React Developer', 'employer_name': 'Acme',
    'job_apply_link': 'https://boards.greenhouse.io/acme/1?gh_jid=1&utm_source=google', 'job_city': 'Austin', 'job_state': 'TX',
    'job_min_salary': 90000, 'job_max_salary': 120000, 'job_salary_period': 'YEAR',
    'job_employment_types': ['FULLTIME'],
}


def reply(data, status=200):
    return Mock(status_code=status, ok=status < 400, json=lambda: {'data': data})


@override_settings(JSEARCH_API_KEY='secret-key', RAPIDAPI_KEY='')
class FindJobsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)
        self.url = reverse('find_jobs_search')

    def search(self, **params):
        return self.client.get(self.url, {'keywords': 'developer', **params})

    def test_login_required(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('find_jobs')).status_code, 302)
        self.assertEqual(self.search().status_code, 302)

    def test_page_lists_only_own_tracked_links(self):
        other = User.objects.create_user('b', 'b@example.com', 'pw')
        for user, link in ((self.user, 'https://mine.example'), (other, 'https://theirs.example')):
            JobApplication.objects.create(user=user, job_title='x', company='y', job_link=link)
        page = self.client.get(reverse('find_jobs'))
        self.assertContains(page, 'https://mine.example')
        self.assertNotContains(page, 'https://theirs.example')

    @patch('jobs.job_search.requests.get')
    def test_search_sends_filters_and_cleans_jobs(self, get):
        get.return_value = reply({'jobs': [JOB], 'cursor': 'next'})
        r = self.search(keywords='react', location='Austin, TX', level='no_degree', type='bogus', remote='1')
        self.assertEqual(get.call_args.kwargs['params'], {
            'query': 'react in Austin, TX', 'country': 'us', 'date_posted': 'week',
            'job_requirements': 'no_degree', 'work_from_home': 'true'})
        self.assertNotContains(r, 'secret-key')
        data = r.json()
        self.assertEqual(data['cursor'], 'next')
        job = data['jobs'][0]
        self.assertEqual((job['location'], job['salary_range'], job['employment_type'], job['score']),
                         ('Austin, TX', '90,000 – 120,000 / year', 'full_time', 1))
        self.assertEqual((job['link'], job['platform']), ('https://boards.greenhouse.io/acme/1?gh_jid=1', 'Greenhouse'))

    @patch('jobs.job_search.requests.get')
    def test_accepts_list_response_and_drops_other_boards(self, get):
        get.return_value = reply([{**JOB, 'job_apply_link': 'javascript:alert(1)'},
                                  {**JOB, 'job_apply_link': 'https://www.indeed.com/viewjob?jk=1'}, JOB])
        data = self.search().json()
        self.assertEqual((len(data['jobs']), data['other_boards']), (1, ['', 'indeed.com']))

    @patch('jobs.job_search.requests.get')
    def test_repeat_search_is_cached(self, get):
        get.return_value = reply([JOB])
        self.search()
        self.search(exclude='react')
        self.assertEqual(get.call_count, 1)

    @patch('jobs.job_search.USER_DAILY_LIMIT', 1)
    @patch('jobs.job_search.requests.get')
    def test_daily_limit(self, get):
        get.return_value = reply([JOB])
        self.search(keywords='one')
        self.assertIn('for today', self.search(keywords='two').json()['error'])
        self.assertEqual(get.call_count, 1)

    @patch('jobs.job_search.requests.get')
    def test_errors_are_readable(self, get):
        for status, text in ((403, 'API key'), (429, 'limit'), (500, 'unexpected')):
            get.return_value = reply(None, status)
            r = self.search()
            self.assertEqual(r.status_code, 502)
            self.assertIn(text, r.json()['error'])
        with override_settings(JSEARCH_API_KEY=''):
            self.assertIn('not set up', self.search().json()['error'])
        self.assertIn('skill or job title', self.search(keywords=' ').json()['error'])

    @patch('jobs.job_search.requests.get')
    def test_tops_up_from_linkedin(self, get):
        def answer(url, params, **kwargs):
            if 'via linkedin' in params['query']:
                n = params.get('cursor', 'first')
                return reply({'jobs': [{**JOB, 'job_id': n, 'job_title': 'Dev ' + n,
                                        'job_apply_link': 'https://www.linkedin.com/jobs/view/' + n}], 'cursor': 'next'})
            return reply({'jobs': [{**JOB, 'job_apply_link': 'https://www.indeed.com/1'}] * 10, 'cursor': 'main'})
        get.side_effect = answer
        data = self.search(keywords='Tesla', location='Austin').json()
        self.assertEqual(([j['platform'] for j in data['jobs']], data['other_boards']), (['LinkedIn'], ['indeed.com'] * 10))
        self.assertEqual(get.call_args.kwargs['params']['query'], 'Tesla in Austin via linkedin')
        more = self.search(keywords='Tesla', location='Austin', cursor=data['cursor']).json()
        self.assertEqual(more['jobs'][0]['title'], 'Dev next')
        self.assertEqual(get.call_count, 3)
        with patch('jobs.job_search.USER_DAILY_LIMIT', 4):  # no request left for the top-up
            self.assertEqual(self.search(keywords='Ford').status_code, 200)

    @patch('jobs.job_search.requests.get')
    def test_hides_titles_and_scores_keywords(self, get):
        get.return_value = reply([JOB, {**JOB, 'job_id': '2', 'job_title': 'Senior Java Developer'}])
        jobs = self.search(keywords='react developer', exclude='senior, lead').json()['jobs']
        self.assertEqual([(j['title'], j['score']) for j in jobs], [('React Developer', 1)])
        self.assertEqual(job_search.relevance('Java Developer', 'react developer'), .5)

    @patch('jobs.job_search.requests.get')
    def test_posting_details(self, get):
        get.return_value = reply([
            {**JOB, 'job_highlights': {'Qualifications': ['Python', ' ', None], 'Benefits': ['A long sentence']},
             'benefits_extended': ['Equity'], 'work_arrangement': 'hybrid'},
            {**JOB, 'job_id': '2', 'job_highlights': None}])
        a, b = self.search().json()['jobs']
        self.assertEqual((a['requirements'], a['benefits'], a['arrangement']), (['Python'], ['Equity'], 'hybrid'))
        self.assertEqual((b['requirements'], b['duties'], b['benefits']), ([], [], []))

    def test_date_windows(self):
        today = date(2026, 12, 25)

        def window(**p):
            return job_search.date_window(p, today)
        self.assertEqual(window(date='week'), ('week', None, None))
        self.assertEqual(window(date='14days'), ('month', date(2026, 12, 11), None))
        self.assertEqual(window(date='days', days='2')[0], '3days')
        self.assertEqual(window(date='days', days='90')[0], 'all')
        self.assertEqual(window(date='range', **{'from': '2026-12-20', 'to': '2026-12-22'}),
                         ('week', date(2026, 12, 20), date(2026, 12, 22)))
        for bad in ({'date': 'days', 'days': '0'}, {'date': 'range'},
                    {'date': 'range', 'from': '2026-12-20', 'to': '2026-12-01'},
                    {'date': 'range', 'from': '2027-01-01'}):
            with self.assertRaises(job_search.JobSearchError):
                window(**bad)

    @patch('jobs.job_search.requests.get')
    def test_custom_dates_trim_results(self, get):
        def posted(days):
            return (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
        get.return_value = reply([{**JOB, 'job_id': str(d), 'job_posted_at_timestamp': posted(d)} for d in (1, 9, 20)])
        data = self.search(date='days', days='10').json()
        self.assertEqual([j['id'] for j in data['jobs']], ['1', '9'])
        self.assertEqual(data['outside_dates'], 1)


RESUME = """Jane Doe
Summary
Developer who enjoys building things for people.
Work Experience
Engineer, Acme   Jan 2020 - Dec 2021
Engineer, Beta   06/2021 - 06/2023
Education
B.S. Computer Science, 2014 - 2018
Skills
Python, Django, Postgres, JS, React.js, AWS
"""


MEDIA = tempfile.mkdtemp()


def tearDownModule():
    shutil.rmtree(MEDIA, ignore_errors=True)


@override_settings(MEDIA_ROOT=MEDIA)
class AttachResumeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)
        self.form = {'job_title': 'Dev', 'company': 'Acme', 'status': 'applied', 'applied_date': '2026-12-25'}

    def upload(self, extra=''):
        body = (RESUME + extra).encode()
        self.client.post(reverse('resumes'), {'action': 'add', 'file': SimpleUploadedFile('cv.txt', body)})
        Resume.objects.latest('pk').make_main()
        return body

    def add(self, **extra):
        self.client.post(reverse('add_application'), {**self.form, **extra})
        return JobApplication.objects.latest('id')

    def test_copy_survives_replacing_and_removing(self):
        first = self.upload()
        self.assertContains(self.client.get(reverse('add_application')), 'Attach <b>cv.txt</b>')
        app = self.add(use_saved='1')
        self.upload('second version')
        for resume in Resume.objects.all():
            self.client.post(reverse('resumes'), {'action': 'remove', 'resume': resume.pk})
        self.assertEqual(app.resume.read(), first)
        self.assertNotContains(self.client.get(reverse('add_application')), 'name="use_saved"')

    def test_other_file_or_unticked_box_wins(self):
        self.upload()
        self.assertFalse(self.add().resume)
        app = self.add(use_saved='1', resume=SimpleUploadedFile('tailored.pdf', b'other'))
        self.assertEqual(app.resume.read(), b'other')

    def test_missing_file_does_not_lose_the_application(self):
        self.upload()
        file = Resume.objects.get().file
        file.storage.delete(file.name)
        self.assertFalse(self.add(use_saved='1').resume)

    def tailor(self, link='https://example.com/1', **extra):
        text = RESUME + 'Kubernetes and Terraform'
        return self.client.post(reverse('find_jobs_tailored'), {
            'id': 'x', 'link': link, 'needs': json.dumps({'required': ['Python', 'Kubernetes']}),
            'resume': SimpleUploadedFile('for-acme.txt', text.encode()), **extra}).json()

    def match(self):
        body = json.dumps({'jobs': [{'id': 'x', 'link': 'https://example.com/1', 'needs': {'required': ['Python', 'Kubernetes']}}]})
        return self.client.post(reverse('find_jobs_match'), body, content_type='application/json').json()

    def test_tailored_resume_scores_and_attaches(self):
        self.upload()
        made = self.tailor()['tailored']
        self.assertEqual((made['filename'], made['match']['overall']), ('for-acme.txt', 100))
        both = self.match()
        self.assertEqual((both['matches']['x']['overall'], both['tailored']['x']['match']['overall']), (50, 100))
        page = self.client.get(reverse('add_application'), {'tailored': made['pk']})
        self.assertContains(page, 'for-acme.txt</b>, tailored to this job')
        self.assertIn(b'Kubernetes', self.add(use_saved='1', tailored=made['pk']).resume.read())
        self.assertNotIn(b'Kubernetes', self.add(use_saved='1').resume.read())
        self.tailor(action='remove')
        self.assertEqual(self.match()['tailored'], {})

    def test_tailored_resume_is_private(self):
        pk = self.tailor()['tailored']['pk']
        self.client.force_login(User.objects.create_user('b', 'b@example.com', 'pw'))
        self.assertEqual(self.match()['tailored'], {})
        self.assertFalse(self.add(use_saved='1', tailored=pk).resume)

    def test_extension_prefers_the_tailored_one(self):
        self.upload()
        self.tailor()
        self.client.post(reverse('api_applications'), json.dumps({**self.form, 'job_link': 'https://example.com/1'}),
                         content_type='application/json',
                         headers={'Authorization': f'Token {AuthToken.create_for_user(self.user).token}'})
        self.assertIn(b'Kubernetes', JobApplication.objects.get().resume.read())

    def test_replace_from_application_page(self):
        app = self.add(resume=SimpleUploadedFile('old.pdf', b'old'))
        url = reverse('replace_resume', args=[app.pk])
        self.client.post(url, {'resume': SimpleUploadedFile('notes.exe', b'no')})
        app.refresh_from_db()
        self.assertEqual(app.resume.read(), b'old')
        self.client.post(url, {'resume': SimpleUploadedFile('new.pdf', b'new')})
        app.refresh_from_db()
        self.assertEqual(app.resume.read(), b'new')
        self.client.force_login(User.objects.create_user('b', 'b@example.com', 'pw'))
        self.assertEqual(self.client.post(url).status_code, 404)

    def test_extension_attaches_it_too(self):
        body = self.upload()
        token = AuthToken.create_for_user(self.user).token
        r = self.client.post(reverse('api_applications'), json.dumps(self.form), content_type='application/json',
                             headers={'Authorization': f'Token {token}'})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(JobApplication.objects.get().resume.read(), body)


@override_settings(MEDIA_ROOT=MEDIA)
class ResumeMatchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)

    def test_years_merge_overlaps_and_skip_education(self):
        self.assertEqual(resume_match.estimate_years(RESUME), 3.5)
        self.assertEqual(resume_match.estimate_years('Experience\nX 2020 – Present', date(2023, 1, 5)), 3.1)
        self.assertEqual(resume_match.estimate_years('Over 6 years of experience in sales'), 6)
        self.assertIsNone(resume_match.estimate_years('Skills\nPython'))

    def test_uses_jsearch_requirements(self):
        needs = resume_match.job_needs({
            'job_description': 'Know Kubernetes.', 'required_technologies': ['PostgreSQL', 'JavaScript'],
            'preferred_technologies': ['Go', 'PostgreSQL'], 'required_experience_years': 7,
            'education_required': {'level': 'master'}})
        self.assertEqual(needs, {'required': ['PostgreSQL', 'JavaScript', 'Kubernetes'],
                                 'preferred': ['Go'], 'years': 7, 'degree': 4})
        m = resume_match.match(RESUME, 3.5, needs)
        self.assertEqual((m['keyword'], m['experience'], m['education']), (57, 50, 50))
        self.assertEqual(m['overall'], 48)
        self.assertEqual(m['missing'], ['Kubernetes', 'Go'])

    def test_falls_back_to_reading_the_description(self):
        needs = resume_match.job_needs({'job_description':
            "Bachelor's degree. 3-5 years of professional experience with Python and AWS. Excel at teamwork; go to market."})
        self.assertEqual((needs['years'], needs['degree']), (3, 3))
        self.assertEqual(needs['required'], ['Python', 'AWS'])
        empty = resume_match.match(RESUME, 3, resume_match.job_needs({'job_description': 'Join us!'}))
        self.assertIsNone(empty['overall'])

    def test_degree_words_that_are_not_degrees(self):
        self.assertEqual(resume_match.highest_degree('Scrum Master, MS Office, MS Excel'), 0)
        self.assertEqual(resume_match.highest_degree('MS in Data Science'), 4)

    def docx(self, text):
        out = io.BytesIO()
        w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        body = ''.join(f'<w:p><w:r><w:t>{line}</w:t></w:r></w:p>' for line in text.splitlines())
        with zipfile.ZipFile(out, 'w') as z:
            z.writestr('word/document.xml', f'<w:document {w}><w:body>{body}</w:body></w:document>')
        return out.getvalue()

    def post(self, **data):
        return self.client.post(reverse('resumes'), data, follow=True)

    def score(self):
        body = json.dumps({'jobs': [{'id': 'x', 'needs': {'required': ['Python', 'Kubernetes'], 'years': 5}}]})
        return self.client.post(reverse('find_jobs_match'), body, content_type='application/json').json()['matches']['x']

    def test_keep_several_and_pick_the_main_one(self):
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            page = self.post(action='add', file=SimpleUploadedFile('cv.docx', self.docx(RESUME)))
            self.assertContains(page, 'cv.docx was added')
            first = Resume.objects.get()
            self.assertEqual((first.is_main, first.years), (True, 3.5))
            self.assertEqual(self.post(action='years', resume=first.pk, years='5').context['shown'].years, 5)
            self.assertContains(self.post(action='years', resume=first.pk, years='nan'), 'from 0 to 60')
            self.assertEqual(self.score()['missing'], ['Kubernetes'])

            self.post(action='add', file=SimpleUploadedFile('ops.txt', (RESUME + 'Kubernetes').encode()))
            second = Resume.objects.latest('pk')
            self.assertEqual((second.is_main, second.years), (False, 5))
            self.assertEqual(self.score()['missing'], ['Kubernetes'])  # still scored with the main one
            self.assertContains(self.post(action='main', resume=second.pk), 'ops.txt is now your main resume')
            self.assertEqual(self.score()['missing'], [])
            self.assertEqual(Resume.objects.filter(is_main=True).count(), 1)

            self.assertEqual(self.client.get(reverse('resume_file', args=[second.pk])).status_code, 200)
            self.post(action='remove', resume=second.pk)
            self.assertEqual(Resume.main(self.user), first)

    def test_resumes_are_private(self):
        mine = Resume.objects.create(user=self.user, filename='cv.docx', text='SQL')
        self.client.force_login(User.objects.create_user('b', 'b@example.com', 'pw'))
        self.assertNotContains(self.client.get(reverse('find_jobs')), 'cv.docx')
        self.assertNotContains(self.client.get(reverse('resumes') + f'?resume={mine.pk}'), 'cv.docx')
        self.assertEqual(self.client.get(reverse('resume_file', args=[mine.pk])).status_code, 404)
        for action in ('main', 'remove', 'years'):
            self.assertEqual(self.post(action=action, resume=mine.pk).status_code, 404)

    def test_bad_files(self):
        for name, data in (('cv.doc', b'x'), ('cv.pdf', b'not a pdf'), ('cv.docx', b'nope'), ('cv.txt', b'short')):
            self.post(action='add', file=SimpleUploadedFile(name, data))
        self.assertFalse(Resume.objects.exists())


class CompanySizeTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_size_stated_in_posting(self):
        for text, size in (('We have over 1,200 employees', 1200), ('a team of 45 people', None),
                           ('a 60-person startup', 60), ('Company size: 51-200 employees', 200)):
            self.assertEqual(company_size.stated_size(text), size, text)

    @patch('jobs.company_size.requests.post')
    def test_lookup_prefers_website_and_latest_figure(self, post):
        def row(item, n, when, **match):
            return {'item': {'value': item}, 'employees': {'value': n}, 'when': {'value': when},
                    **{k: {'value': v} for k, v in match.items()}}
        post.return_value = Mock(json=lambda: {'results': {'bindings': [
            row('Q1', '900', '2024', site='https://www.acme.com/'), row('Q1', '100', '2010', site='https://www.acme.com/'),
            row('Q2', '99999', '2024', name='Acme'), row('Q3', '7000', '2024', name='Beta')]}})
        ask = [{'name': 'Acme', 'website': 'https://acme.com/jobs'}, {'name': 'Beta, Inc.'}, {'name': 'Zed "x"'}]
        self.assertEqual(company_size.sizes(ask), {'Acme': 900, 'Beta, Inc.': 7000, 'Zed "x"': 0})
        self.assertIn(r'"Zed \"x\""@en', post.call_args.kwargs['data']['query'])
        company_size.sizes(ask)
        self.assertEqual(post.call_count, 1)

    @patch('jobs.company_size.requests.post', side_effect=company_size.requests.ConnectionError)
    def test_lookup_failure_is_quiet(self, post):
        self.assertEqual(company_size.sizes([{'name': 'Acme'}]), {})


class PageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)

    def add(self, status, days):
        return JobApplication.objects.create(user=self.user, job_title=f'{status} job', company='Acme',
                                             status=status, applied_date=date.today() - timedelta(days=days))

    def test_overview(self):
        self.assertRedirects(self.client.get(reverse('dashboard')), reverse('application_list'))
        r = self.client.get(reverse('application_list'))
        self.assertContains(r, 'No applications yet')
        self.assertIsNone(r.context['overview'])
        for status, days in (('applied', 60), ('interview', 3), ('accepted', 5), ('rejected', 90)):
            self.add(status, days)
        o = self.client.get(reverse('application_list')).context['overview']
        self.assertEqual([q['days'] for q in o['quiet']], [60])
        self.assertEqual((o['total'], o['week'], o['active'], o['offers'], o['rate']), (4, 2, 1, 1, 50))
        self.assertEqual([len(o['chart'][k]['data']) for k in ('day', 'week', 'month')], [30, 12, 6])
        self.assertEqual([sum(o['chart'][k]['data']) for k in ('day', 'month', 'year')], [2, 4, 4])

    def test_a_hidden_field_cannot_block_a_search(self):
        Resume.objects.create(user=self.user, filename='r.pdf', text='SQL', years=3.7)
        self.assertContains(self.client.get(reverse('find_jobs')), '<form id="findForm" class="filters" novalidate>')

    def test_odd_company_names(self):
        for company in ('R/GA', '', '/', '..', 'A?b#c', "O'Neil \"Q\" \\", '日本', '%zz'):
            JobApplication.objects.all().delete()
            JobApplication.objects.create(user=self.user, company=company, job_title='T', applied_date=date.today() - timedelta(days=20))
            for page in ('application_list', 'email_tracking'):
                self.assertEqual(self.client.get(reverse(page)).status_code, 200, (company, page))
            self.assertEqual(self.client.get(reverse('application_detail', args=[JobApplication.objects.get().pk])).status_code, 200, company)

    def test_list_filters_and_sorts(self):
        for status, days in (('applied', 40), ('rejected', 3), ('applied', 1)):
            self.add(status, days)
        def shown(**params):
            r = self.client.get(reverse('application_list'), params)
            return [a.pk for a in r.context['apps']], r
        newest, r = shown()
        self.assertEqual([(label, n) for _, label, n in r.context['filters']], [('All', 3), ('Applied', 2), ('Rejected', 1)])
        self.assertContains(r, (date.today() - timedelta(days=40)).strftime('%B %Y'))
        self.assertEqual(shown(sort='oldest')[0], newest[::-1])
        self.assertEqual(len(shown(status='applied', sort='company')[0]), 2)
        self.assertEqual(shown(sort='nonsense', page='99')[0], newest)
        self.assertContains(shown(status='offer')[1], 'No matches')

    def test_every_status_has_a_detail_page(self):
        for status, _ in JobApplication.STATUS_CHOICES:
            r = self.client.get(reverse('application_detail', args=[self.add(status, 1).pk]))
            self.assertEqual(sum(s['now'] for s in r.context['stages']), 0 if status in ('rejected', 'withdrawn') else 1)

    def test_other_pages_load(self):
        pk = self.add('applied', 1).pk
        for name, args in (('application_list', []), ('add_application', []), ('edit_application', [pk]),
                           ('delete_application', [pk]), ('user_settings', []), ('api_extension_token', [])):
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200, name)
        self.client.logout()
        for name in ('landing', 'account_login', 'account_signup'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)


class ApplyLinkTests(TestCase):
    def test_platform(self):
        for url, company, site, name in (
                ('https://acme.wd5.myworkdayjobs.com/x', '', '', 'Workday'),
                ('https://jobs.ashbyhq.com/acme/1', '', '', 'Ashby'),
                ('https://www.linkedin.com/jobs/view/1', '', '', 'LinkedIn'),
                ('https://careers.acme.com/1', 'Other', 'https://www.acme.com', 'Company site'),
                ('https://www.acmecareers.com/1', 'Acme', '', 'Company site'),
                ('https://randomjobs.net/1', 'Acme', 'https://acme.com', ''),
                ('https://jobgether.com/1', 'Jobgether', 'https://jobgether.com', ''),
                ('https://notgreenhouse.io.evil.net/1', '', '', ''),
                ('javascript:alert(1)', 'Acme', '', ''), (None, '', '', '')):
            self.assertEqual(platform(url, company, site), name, url)

    def test_employer_beats_linkedin_beats_nothing(self):
        def job(*links):
            return {'employer_name': 'Acme', 'job_apply_link': 'https://indeed.com/1',
                    'apply_options': [{'apply_link': link} for link in links]}
        linkedin, lever = 'https://linkedin.com/jobs/1', 'https://jobs.lever.co/acme/1'
        self.assertEqual(best_link(job(linkedin, lever)), (lever, 'Lever'))
        self.assertEqual(best_link(job(linkedin)), (linkedin, 'LinkedIn'))
        self.assertEqual(best_link(job('https://bebee.com/1')), ('', ''))

    def test_company_tiers(self):
        for name, value in (('Google LLC', 3), ('Amazon.com, Inc.', 3), ('D. E. Shaw', 3), ('Meta Financial Group', None),
                            ('AT&T', 2), ('Insight Global', 0), ('Acme Staffing', 0), ('Tiny Startup', None)):
            self.assertEqual(tier(name), value, name)


@override_settings(MEDIA_ROOT=MEDIA)
@patch.dict('os.environ', {'GROQ_API_KEY': 'k'})
class AtsTests(TestCase):
    AI = {'keywords': 80, 'experience': '60', 'title': 140, 'summary': 'Fine.', 'missing': ['Kafka'], 'fixes': ['Do it', '']}

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)

    def ask(self, **job):
        body = {'id': 'x', 'title': 'Dev', 'company': 'Acme', 'description': 'Python and Kafka', **job}
        return self.client.post(reverse('find_jobs_ats'), json.dumps(body), content_type='application/json')

    def ai(self, content, status=200):
        return Mock(status_code=status, json=lambda: {'choices': [{'message': {'content': content}}]})

    def test_score(self):
        self.assertIn('Add your resume', self.ask().json()['error'])
        Resume.objects.create(user=self.user, filename='cv.pdf', text=RESUME + 'jane@doe.com (415) 555-0100 linkedin.com/in/jane')
        with patch('jobs.ats_check.requests.post', return_value=self.ai(json.dumps(self.AI))) as post:
            a = self.ask().json()['ats']
            self.ask()
        self.assertEqual(post.call_count, 1)
        sent = str(post.call_args.kwargs['json'])
        self.assertIn('Django', sent)
        for private in ('jane@doe.com', '555-0100', 'in/jane'):
            self.assertNotIn(private, sent)
        self.assertEqual((a['title'], a['fixes'], a['filename']), (100, ['Do it'], 'cv.pdf'))
        # RESUME is only short of the length check.
        self.assertEqual((a['format'], a['format_problems']), (88, ['Not about one to two pages long']))
        self.assertEqual(a['overall'], round(80 * .45 + 60 * .25 + 100 * .1 + 88 * .2))

    def test_problems_are_readable(self):
        Resume.objects.create(user=self.user, filename='cv.pdf', text=RESUME)
        self.assertIn('no description', self.ask(description='').json()['error'])
        for reply_, text in ((self.ai('{}', 429), 'limit'), (self.ai('nope'), 'could not be read'), (self.ai('{}', 401), 'key')):
            with patch('jobs.ats_check.requests.post', return_value=reply_):
                self.assertIn(text, self.ask().json()['error'])
        with patch.dict('os.environ', {'GROQ_API_KEY': ''}):
            self.assertIn('GROQ_API_KEY', self.ask().json()['error'])


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


GREENHOUSE = {'jobs': [
    {'id': 1, 'title': 'Data Analyst', 'absolute_url': 'https://stripe.com/jobs/1', 'location': {'name': 'Austin, TX'}, 'first_published': ago(2),
     'content': '&lt;p&gt;Join us.&lt;/p&gt;&lt;h3&gt;What you need&lt;/h3&gt;&lt;ul&gt;&lt;li&gt;SQL &amp;amp; Python&lt;/li&gt;&lt;li&gt;2+ years of experience&lt;/li&gt;&lt;/ul&gt;&lt;p&gt;Pay: $90,000 - $120,000&lt;/p&gt;'},
    {'id': 2, 'title': 'Senior Data Analyst', 'absolute_url': 'https://stripe.com/jobs/2', 'location': {'name': 'Dublin, Ireland'}, 'first_published': ago(1), 'content': ''},
    {'id': 3, 'title': 'Data Analyst, Old', 'absolute_url': 'https://stripe.com/jobs/3', 'location': {'name': 'Austin, TX'}, 'first_published': ago(400), 'content': ''}]}
LEVER = [{'id': 'a', 'text': 'Data Analyst', 'hostedUrl': 'https://jobs.lever.co/tiny/a', 'createdAt': datetime.now().timestamp() * 1000,
          'categories': {'commitment': 'Full-time', 'allLocations': ['New York, NY', 'London']}, 'workplaceType': 'hybrid', 'country': 'US',
          'descriptionPlain': 'Hello', 'lists': [{'text': 'Responsibilities', 'content': '<li>Build dashboards</li>'}],
          'salaryRange': {'min': 80000, 'max': 95000, 'currency': 'USD'}}]
ASHBY = {'jobs': [
    {'id': 'x', 'title': 'Backend Engineer', 'jobUrl': 'https://jobs.ashbyhq.com/openai/x', 'location': 'Remote', 'publishedAt': ago(5), 'isListed': True,
     'employmentType': 'FullTime', 'isRemote': True, 'descriptionPlain': 'Python and Kafka', 'compensation': {'scrapeableCompensationSalarySummary': '$200K - $300K'}},
    {'id': 'y', 'title': 'Hidden', 'jobUrl': 'https://jobs.ashbyhq.com/openai/y', 'isListed': False}]}


PAGES = {
    'stripe': GREENHOUSE, 'tiny': LEVER, 'openai': ASHBY,
    'huge': {'name': 'Huge', 'jobs': [{'shortcode': 'W1', 'title': 'Data Engineer', 'url': 'https://apply.workable.com/j/W1', 'telecommuting': False,
             'employment_type': 'Full-time', 'published_on': ago(3)[:10], 'country': 'United States', 'city': 'Denver', 'state': 'Colorado', 'description': '<p>Spark</p>'}]},
    'rec': {'offers': [{'id': 5, 'title': 'Verkäufer', 'careers_url': 'https://rec.recruitee.com/o/v', 'location': 'Berlin, Deutschland', 'country_code': 'DE',
            'salary': {'min': '40000', 'max': '50000', 'currency': 'EUR', 'period': 'year'}, 'published_at': '2026-10-13 10:58:56 UTC', 'description': '<p>Hi</p>'}]},
    'bre': [{'id': 'b1', 'name': 'Driver', 'url': 'https://bre.breezy.hr/p/b1', 'published_date': ago(1), 'type': {'name': 'Contract'}, 'salary': '',
             'location': {'name': 'Louisville, KY', 'country': {'id': 'US'}, 'is_remote': True}, 'company': {'name': 'Bre Logistics'}, 'locations': []}],
    'rip': {'items': [{'id': 'r1', 'name': 'Ops Manager', 'url': 'https://ats.rippling.com/rip/jobs/r1',
            'locations': [{'name': 'New York, NY', 'countryCode': 'US', 'workplaceType': 'HYBRID'}]}], 'totalPages': 1},
    'pin': {'data': [{'id': '7', 'title': 'Inspector', 'url': 'https://pin.pinpointhq.com/7', 'location': {'name': 'Cincinnati, OH'}, 'employment_type': 'full_time',
            'workplace_type': 'onsite', 'description': '<div>Look at things</div>', 'compensation': None}]},
    'bam': {'result': [{'id': '190', 'jobOpeningName': 'Adjunct Faculty', 'employmentStatusLabel': 'Part-Time', 'isRemote': None, 'locationType': '2',
            'location': {'city': 'Pikeville', 'state': 'Kentucky'}, 'atsLocation': {'country': None, 'city': None}}]},
    'pay': '<script>window.pageData = {"Jobs":[{"JobId":9,"JobTitle":"Cook &amp; Server","JobLocation":{"City":"Reno","State":"NV"},"IsRemote":false,"PublishedDate":"2026-12-20T00:00:00"}]};\n</script>',
    'per': '<workzag-jobs><position><id>3</id><name>Pfleger</name><office>München</office><createdAt>2026-12-01T10:00:00+00:00</createdAt><employmentType>permanent</employmentType><jobDescriptions><jobDescription><name>Aufgaben</name><value><![CDATA[<ul><li>Helfen</li></ul>]]></value></jobDescription></jobDescriptions></position></workzag-jobs>',
    'tea': '<rss xmlns:tt="https://teamtailor.com/locations"><channel><item><title>Barista</title><link>https://tea.teamtailor.com/jobs/1</link><guid>g1</guid><pubDate>Mon, 21 Dec 2026 08:00:00 +0000</pubDate><remoteStatus>none</remoteStatus><description>&lt;p&gt;Coffee&lt;/p&gt;</description><tt:locations><tt:location><tt:city>Stockholm</tt:city><tt:country>Sweden</tt:country></tt:location></tt:locations></item></channel></rss>',
}
LIST = [('greenhouse', 'stripe', 'Stripe'), ('lever', 'tiny', 'Tiny Co'), ('ashby', 'openai', 'OpenAI'), ('workday', 'acme/wd5/Jobs', 'Acme'),
        ('workable', 'huge', ''), ('recruitee', 'rec', ''), ('breezy', 'bre', ''), ('rippling', 'rip', ''), ('pinpoint', 'pin', ''), ('bamboohr', 'bam', ''),
        ('paylocity', 'pay', 'Diner'), ('personio', 'per', ''), ('teamtailor', 'tea', '')]


class Web:
    """Stands in for every company's site."""
    robots = ''

    def __init__(self):
        self.pages = dict(PAGES)
        self.workday = [('Data Analyst', '/job/US-CA-Santa-Clara/Data-Analyst_J1', '2 Locations', 'Posted 3 Days Ago'),
                        ('Store Manager', '/job/Store-214/Store-Manager_J2', 'Store 214', 'Posted 30+ Days Ago')]
        self.headers = {}
        self.status = 200

    def reply(self, body, status=200):
        r = Mock(status_code=status, ok=status == 200, headers={}, text=body if isinstance(body, str) else '', content=body.encode() if isinstance(body, str) else b'')
        r.json = Mock(side_effect=ValueError) if isinstance(body, str) else lambda: body
        return r

    def get(self, url, **kwargs):
        if url.endswith('/robots.txt'):
            return self.reply(self.robots)
        if '/wday/cxs/' in url:
            return self.reply({'jobPostingInfo': {'title': 'Data Analyst', 'location': 'Santa Clara, CA', 'additionalLocations': ['Austin, TX'],
                               'jobDescription': '<p>Requirements</p><ul><li>SQL and Tableau</li><li>4 years of experience</li></ul>', 'timeType': 'Full time',
                               'startDate': ago(4)[:10], 'country': {'descriptor': 'United States of America'}}}, self.status)
        page = next((p for slug, p in self.pages.items() if f'/{slug}/' in url + '/' or f'/{slug}?' in url or f'//{slug}.' in url), None)
        return self.reply(page or '', 200 if page is not None else 404)

    def post(self, url, json=None, **kwargs):
        jobs = [{'title': t, 'externalPath': p, 'locationsText': l, 'postedOn': d} for t, p, l, d in self.workday]
        chosen = json['appliedFacets'].get('family')
        jobs = [j for j in jobs if not chosen or j['title'].startswith(chosen[0])]
        at = json['offset']
        return self.reply({'total': (min(len(jobs), 2000) if not at else 0), 'jobPostings': jobs[at:at + 20] if at < 2000 else [],
                           'facets': [{'facetParameter': 'family', 'values': [{'id': 'A', 'count': 1500}, {'id': 'B', 'count': 900}]}]})


class Collected(TestCase):
    """collect() reads in worker threads, so here each company is read and saved in turn."""

    def setUp(self):
        cache.clear()
        feeds._robots.clear()
        self.user = User.objects.create_user('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)
        self.web = Web()
        for target, value in (('jobs.boards._listed', Mock(return_value=LIST)), ('jobs.feeds._session', Mock(return_value=self.web)), ('jobs.feeds.time.sleep', Mock())):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        boards.sync_list()
        self.collect()

    def collect(self):
        for board in Board.objects.all():
            try:
                boards._save(board, *feeds.read(board.source, board.slug))
            except (feeds.Gone, feeds.Unavailable) as e:
                boards._save_failure(board, isinstance(e, feeds.Gone))

    def search(self, jsearch=(), **params):
        with override_settings(JSEARCH_API_KEY='k'), patch('jobs.job_search.requests.get', return_value=reply(list(jsearch))):
            return self.client.get(reverse('find_jobs_search'), {'keywords': 'data analyst', 'date': 'all', **params}).json()

    def names(self, **params):
        return [(j['title'], j['company']) for j in self.search(**params)['jobs']]

    def job(self, source, **kwargs):
        return BoardJob.objects.get(board__source=source, **kwargs)


class CollectionTests(Collected):
    def test_reads_every_system(self):
        self.assertEqual(set(Board.objects.values_list('failures', flat=True)), {0})
        job = self.job('greenhouse', title='Data Analyst')
        self.assertEqual((job.countries, job.pay, job.years), (',us,', '$90,000 - $120,000', 2))
        self.assertEqual(boards.sections(job.text.description)['requirements'], ['SQL & Python', '2+ years of experience'])
        job = self.job('lever')
        self.assertEqual((job.countries, job.setting, job.employment_type, job.pay), (',gb,us,', 'hybrid', 'full_time', '80,000 – 95,000 USD'))
        self.assertIn('Responsibilities\n• Build dashboards', job.text.description)
        job = self.job('ashby')
        self.assertEqual((job.countries, job.setting, job.pay), ('', 'remote', '$200K - $300K'))
        job = self.job('workday', title='Data Analyst')
        self.assertEqual((job.location, job.countries, job.posted, job.url), ('US CA Santa Clara', ',us,', date.today() - timedelta(days=3),
                                                                             'https://acme.wd5.myworkdayjobs.com/Jobs/job/US-CA-Santa-Clara/Data-Analyst_J1'))
        self.assertEqual(self.job('workday', title='Store Manager').countries, ',us,')  # as the company's other jobs
        for source, title, countries, kind, setting, company, described in (
                ('workable', 'Data Engineer', ',us,', 'full_time', '', 'Huge', True), ('recruitee', 'Verkäufer', ',de,', '', '', 'Rec', True),
                ('breezy', 'Driver', ',us,', 'contract', 'remote', 'Bre Logistics', False), ('rippling', 'Ops Manager', ',us,', '', 'hybrid', 'Rip', False),
                ('pinpoint', 'Inspector', ',us,', 'full_time', '', 'Pin', True), ('bamboohr', 'Adjunct Faculty', ',us,', 'part_time', '', 'Bam', False),
                ('paylocity', 'Cook & Server', ',us,', '', '', 'Diner', False), ('personio', 'Pfleger', ',de,', 'full_time', '', 'Per', True),
                ('teamtailor', 'Barista', ',xx,', '', '', 'Tea', True)):
            job = self.job(source)
            self.assertEqual((job.title, job.countries, job.employment_type, job.setting, job.board.name, hasattr(job, 'text')),
                             (title, countries, kind, setting, company, described), source)
        self.assertFalse(BoardJob.objects.filter(title__contains='Old').exists())

    def test_refresh_updates_and_removes(self):
        first = self.job('greenhouse', title='Data Analyst').pk
        self.web.pages['stripe'] = {'jobs': [{**GREENHOUSE['jobs'][0], 'title': 'Growth Analyst'}]}
        self.web.workday = self.web.workday[:1] + [('New Role', '/job/US-CA-Santa-Clara/New_J3', 'Austin, TX', '')]
        self.collect()
        self.assertEqual(list(BoardJob.objects.filter(board__slug='stripe').values_list('pk', 'title')), [(first, 'Growth Analyst')])
        self.assertNotIn(('Data Analyst', 'Stripe'), self.names())
        self.assertIn(('Growth Analyst', 'Stripe'), self.names(keywords='growth analyst'))
        self.assertEqual(self.job('workday', title='New Role').posted, date.today())  # no date given, but it wasn't there before
        self.assertFalse(BoardJob.objects.filter(title='Store Manager').exists())
        del self.web.pages['stripe']  # jobs survive a couple of misses, not a page that has gone
        self.collect()
        self.assertTrue(BoardJob.objects.filter(board__slug='stripe').exists())
        self.collect()
        self.collect()
        self.assertFalse(BoardJob.objects.filter(board__slug='stripe').exists())
        self.assertFalse(boards._due().exists())

    def test_offline_keeps_everything(self):
        before = BoardJob.objects.count()
        with patch.object(self.web, 'get', side_effect=feeds.requests.ConnectionError()), patch.object(self.web, 'post', side_effect=feeds.requests.ConnectionError()):
            for _ in range(4):
                self.collect()
        self.assertEqual(BoardJob.objects.count(), before)

    def test_follows_robots_txt(self):
        for rules, board in (('User-agent: *\nDisallow: /jobs/', LIST[3]), ('User-agent: *\nDisallow: /', LIST[9])):
            feeds._robots.clear()
            self.web.robots = rules
            with self.assertRaises((feeds.Gone, feeds.Unavailable)):
                feeds.read(*board[:2])

    def test_quick_read_stops_at_old_or_known_jobs(self):
        def site(days):
            return [(f'Job {i}', f'/job/Austin-TX/{i}', 'Austin, TX', f'Posted {d} Days Ago') for i, d in enumerate(days)]
        self.web.workday = site([2] * 50 + [20] * 100)
        self.assertEqual([len(feeds.workday('acme/wd5/Jobs', set())[1]), feeds.workday('acme/wd5/Jobs', set())[2]], [80, False])
        self.web.workday = site([2] * 200)
        known = {f'/job/Austin-TX/{i}' for i in range(30, 200)}
        _, jobs, complete = feeds.workday('acme/wd5/Jobs', known)
        self.assertEqual((len(jobs), complete), (60, False))
        self.web.workday = site([2] * 900)
        self.assertEqual(len(feeds.workday('acme/wd5/Jobs', set())[1]), 500)
        self.web.workday = site([2] * 30)
        self.assertEqual(feeds.workday('acme/wd5/Jobs', set())[2], True)  # all of it, so closed jobs can be removed

    @override_settings(COLLECT_WORKDAY=True)
    def test_quick_read_never_removes_and_full_read_does(self):
        board = Board.objects.get(source='workday')
        self.assertIsNotNone(board.full_check)
        one = [feeds._job('/job/x/New_J9', 'New Role', 'https://x.test/9', ['Austin, TX'], posted=date.today())]
        Board.objects.update(full_check=None)
        board.refresh_from_db()
        boards._save(board, '', [dict(j) for j in one], False)
        self.assertEqual((board.job_count, board.full_check), (3, None))
        self.assertEqual(list(boards._need_full()), [board])
        boards._save(board, '', [dict(j) for j in one], True, full=True)
        self.assertEqual(board.job_count, 1)
        self.assertFalse(boards._need_full().exists())

    @override_settings(COLLECT_WORKDAY=True)
    def test_newest_everywhere_before_older_jobs(self):
        runs = []
        Board.objects.update(next_check=None, full_check=None)

        def run(rows, full=False):
            runs.append((full, len(rows)))
            Board.objects.filter(pk__in=[b.pk for b in rows]).update(next_check=datetime.now(timezone.utc) + timedelta(days=1))
        with patch('jobs.boards._run', side_effect=run), patch('jobs.boards._fill'):
            boards.collect()
        self.assertEqual(runs, [(False, len(LIST)), (True, 1), (False, 0)])

    def test_closed_job_is_removed_when_opened(self):
        self.web.status = 404
        job = self.job('workday', title='Store Manager')
        self.assertIn('closed', self.client.get(reverse('find_jobs_posting', args=[job.pk])).json()['error'])
        self.assertFalse(BoardJob.objects.filter(pk=job.pk).exists())

    def test_big_workday_site_is_split(self):
        self.web.workday = [(f'{"A" if i < 1500 else "B"} {i}', f'/job/Austin-TX/{i}', 'Austin, TX', 'Posted Today') for i in range(2400)]
        _, jobs, complete = feeds.workday('acme/wd5/Jobs')
        self.assertEqual((len(jobs), complete), (2400, True))

    def test_waits_when_told_to_slow_down(self):
        busy, fine = self.web.reply('', 429), self.web.reply({'ok': 1})
        busy.headers = {'Retry-After': '7'}
        with patch.object(self.web, 'get', side_effect=[busy, fine]), patch('jobs.feeds.time.sleep') as sleep:
            self.assertEqual(feeds._json('https://x.test/'), {'ok': 1})
        self.assertAlmostEqual(max(c.args[0] for c in sleep.mock_calls), 7, delta=.5)

    def read_all(self, answers):
        """Run the reader threads for one system. `answers` is called with each slug."""
        results, rests = queue.Queue(), []
        rows = [Board(pk=1000 + i, source='workday', slug=f'{i}/wd1/x') for i in range(40)]
        clock = [0.0]

        def sleep(seconds):
            if seconds > 0:
                rests.append(seconds)
                clock[0] += seconds
        with patch('jobs.boards._known', return_value=set()), patch('jobs.boards.connection'), patch('jobs.boards.feeds.read', side_effect=answers), patch.dict(feeds.WORKERS, workday=1), \
                patch('jobs.boards.time', Mock(monotonic=lambda: clock[0], sleep=sleep)), self.assertLogs('jobs.boards', 'WARNING'):
            boards._read_all(rows, results)
        out = []
        while (r := results.get_nowait()) is not None:
            out.append(r)
        return out, rests

    def test_struggling_system_gets_a_rest_and_another_go(self):
        calls = []

        def answers(source, slug, known=None):
            calls.append(slug)
            if len(calls) <= 12:
                raise feeds.Unavailable('busy')
            return '', [1], True
        out, rests = self.read_all(answers)
        self.assertEqual((len(out), sum(isinstance(o, Exception) for _, o in out), rests), (40, 0, [60]))

    def test_system_that_never_answers_is_left(self):
        out, rests = self.read_all(Mock(side_effect=feeds.Unavailable('busy')))
        self.assertEqual(rests, [60, 180, 600, 1200])
        self.assertTrue(all(isinstance(o, Exception) for _, o in out))

    def test_one_companys_problem_is_not_the_systems(self):
        def answers(source, slug, known=None):
            if slug != '39/wd1/x':
                raise feeds.Unreadable('401')
            return '', [1], True
        results = queue.Queue()
        with patch('jobs.boards._known', return_value=set()), patch('jobs.boards.connection'), patch('jobs.boards.feeds.read', side_effect=answers), patch.dict(feeds.WORKERS, workday=1):
            with self.assertNoLogs('jobs.boards', 'WARNING'):
                boards._read_all([Board(pk=i, source='workday', slug=f'{i}/wd1/x') for i in range(40)], results)
        self.assertEqual(results.qsize(), 41)

    def test_opening_a_job_never_waits(self):
        self.web.status = 429
        job = self.job('workday', title='Store Manager')
        with patch('jobs.feeds.time.sleep') as sleep, patch.object(self.web, 'get', wraps=self.web.get) as get:
            self.assertIn('error', self.client.get(reverse('find_jobs_posting', args=[job.pk])).json())
        sleep.assert_not_called()
        self.assertEqual(sum('/wday/' in c.args[0] for c in get.mock_calls if c.args), 1)

    def test_failed_company_is_retried_soon_and_servers_are_separate(self):
        calls = []

        def answers(source, slug, known=None):
            calls.append(slug)
            if calls.count('0/wd1/x') == 1 and slug == '0/wd1/x':
                raise feeds.Unavailable('busy')
            return '', [1], True
        with patch('jobs.boards._known', return_value=set()), patch('jobs.boards.connection'), patch('jobs.boards.feeds.read', side_effect=answers), patch.dict(feeds.WORKERS, workday=1):
            boards._read_all([Board(pk=i, source='workday', slug=f'{i}/wd1/x') for i in range(60)], queue.Queue())
        self.assertEqual([i for i, c in enumerate(calls) if c == '0/wd1/x'], [0, 16])
        pace = feeds.Pace()
        pace.slower('https://a.wd1.myworkdayjobs.com/x', 60)
        with patch('jobs.feeds.time.sleep') as sleep:
            pace.wait('https://a.wd5.myworkdayjobs.com/x')
        sleep.assert_not_called()

    def test_pace_slows_and_recovers(self):
        pace, url = feeds.Pace(), 'https://a.wd1.myworkdayjobs.com/x'
        for _ in range(20):
            pace.slower(url)
        self.assertEqual(pace.gap['workday:wd1'], feeds.LONGEST_GAP)
        for _ in range(300):
            pace.fine('https://b.wd1.myworkdayjobs.com/y')
        self.assertEqual(pace.gap['workday:wd1'], feeds.GAP['workday'])

    def test_description_loads_when_opened(self):
        job = next(j for j in self.search()['jobs'] if j['company'] == 'Acme')
        self.assertTrue(job['partial'])
        r = self.client.get(reverse('find_jobs_posting', args=[job['id'].split('-')[-1]])).json()['job']
        self.assertEqual((r['partial'], r['needs']['years'], r['location'], r['type_label']), (False, 4, 'Santa Clara, CA; Austin, TX', 'Full-time'))
        self.assertIn('SQL and Tableau', r['requirements'])
        self.assertIn(('Data Analyst', 'Acme'), self.names(keywords='tableau'))
        self.collect()  # the list hasn't changed, so the details stay
        self.assertEqual(self.job('workday', title='Data Analyst').location, 'Santa Clara, CA; Austin, TX')
        self.web.status = 500
        other = self.job('workday', title='Store Manager')
        self.assertIn('error', self.client.get(reverse('find_jobs_posting', args=[other.pk])).json())

    def check_search(self):
        self.assertEqual(self.names(), [('Data Analyst', 'Stripe'), ('Data Analyst', 'Tiny Co'), ('Data Analyst', 'Acme')])
        self.assertEqual(self.names(country='ie'), [('Senior Data Analyst', 'Stripe')])
        self.assertEqual(self.names(location='Texas'), [('Data Analyst', 'Stripe')])
        self.assertEqual(self.names(location='CA'), [('Data Analyst', 'Acme')])  # written "US-CA-Santa-Clara"
        self.assertEqual(self.names(location='New York, NY'), [('Data Analyst', 'Tiny Co')])
        self.assertEqual(self.names(date='today'), [('Data Analyst', 'Tiny Co')])
        self.assertEqual(self.names(keywords='python engineer', remote='1'), [('Backend Engineer', 'OpenAI')])
        self.assertEqual(self.names(keywords='kafka'), [('Backend Engineer', 'OpenAI')])
        self.assertEqual(self.names(keywords='openai', type='FULLTIME'), [('Backend Engineer', 'OpenAI')])
        self.assertEqual(self.names(keywords='openai', type='INTERN'), [])
        self.assertEqual(self.names(keywords='store managers'), [('Store Manager', 'Acme')])
        self.assertEqual(self.names(keywords='c++ "AND" ('), [])
        self.assertNotIn(('Data Analyst', 'Stripe'), self.names(level='no_experience'))
        self.assertEqual(self.names(exclude='data'), [])

    def check_field(self):
        board = self.job('workday', title='Data Analyst').board
        titles = ['Internship, Chemical Engineer', 'Collision Repair Development Specialist', 'Mobile Engineer', 'Data Engineer, Quality',
                  'Analytics Engineer', 'BI Developer', 'Backend Engineer II',
                  'Finance Manager, Strategy & Analytics', 'Client Manager - Insights & Analytics', 'Data Analyst']
        boards._save(board, '', [feeds._job(t, t, f'https://x.com/{t}', ['Austin, TX'], posted=date.today(), text='Know data analysis, Python and Power BI.')
                                 for t in titles])
        self.assertEqual({t for t, _ in self.names(keywords='data engineer', companies='Acme')}, {'Data Engineer, Quality', 'Analytics Engineer', 'BI Developer'})
        self.assertEqual(self.names(keywords='data engineer', companies='Acme', sort='relevant')[0][0], 'Data Engineer, Quality')
        self.assertEqual({t for t, _ in self.names(keywords='python power bi data engineer', companies='Acme')}, {'Data Engineer, Quality', 'Analytics Engineer', 'BI Developer'})
        self.assertEqual(self.names(keywords='data analyst', companies='Acme'), [('Data Analyst', 'Acme')])
        self.assertIn('Backend Engineer II', {t for t, _ in self.names(keywords='software engineer', companies='Acme')})
        self.assertEqual(self.names(keywords='payroll engineer', companies='Acme'), [])

    def test_own_jobs_come_without_waiting_for_other_sites(self):
        with patch('jobs.job_search._wider') as wider:
            wider.return_value = {'jobs': [], 'cursor': 'next', 'outside_dates': 2, 'other_boards': []}
            url, params = reverse('find_jobs_search'), {'keywords': 'data analyst', 'date': 'all'}
            whole = self.client.get(url, params).json()
            wider.reset_mock()
            own = self.client.get(url, {**params, 'part': 'own'}).json()
            wider.assert_not_called()
            self.assertEqual((own['jobs'], own['total'], own['ask_outside']), (whole['jobs'], whole['total'], True))
            rest = self.client.get(url, {**params, 'part': 'outside', 'own_total': own['total']}).json()
            self.assertEqual((rest['jobs'], rest['cursor'], rest['outside_dates']), ([], whole['cursor'], 2))
            self.assertEqual(wider.call_count, 1)

    def test_daily_file_goes_first_once_there_are_own_jobs(self):
        for have, order in ((True, ['file', 'own', 'own']), (False, ['own', 'file'])):
            done = []
            if not have:
                Board.objects.update(job_count=0)
            with patch('jobs.boards.stapply.due', lambda: 'file' not in done), patch('jobs.boards.stapply.update', lambda: done.append('file')), \
                    patch('jobs.boards._run', lambda *a, **k: done.append('own')), patch('jobs.boards.sync_list'), patch('jobs.boards._fill'):
                boards.collect()
            self.assertEqual(done[:2], order[:2])

    def test_field_must_be_in_the_title(self):
        self.check_field()

    def test_field_must_be_in_the_title_without_the_index(self):
        with patch('jobs.boards.has_index', return_value=False):
            self.check_field()

    def test_search(self):
        self.assertEqual(boards.has_index(), connection.vendor == 'sqlite')
        self.check_search()

    def test_search_without_the_index(self):
        with patch('jobs.boards.has_index', return_value=False):
            self.check_search()

    def check_companies(self):
        both = [('Data Analyst', 'Stripe'), ('Data Analyst', 'Tiny Co')]
        self.assertEqual(self.names(companies='stripe'), both[:1])
        self.assertEqual(self.names(companies='Stripe|Tiny Co'), both)
        self.assertEqual({c for _, c in self.names(keywords='', companies='Acme')}, {'Acme'})
        self.assertEqual(len(self.names(keywords='', companies='Acme')), 2)
        self.assertEqual(self.names(keywords='', companies='Acme', exclude='store'), [('Data Analyst', 'Acme')])
        # The list still offers the other companies in this search.
        self.assertEqual(self.search(companies='Stripe')['companies'], [{'name': n, 'jobs': 1} for n in ('Stripe', 'Acme', 'Tiny Co')])

    def test_company_filter(self):
        self.check_companies()
        with patch('jobs.boards.has_index', return_value=False):
            self.check_companies()

    def test_company_filter_and_jsearch(self):
        tesla = [{**JOB, 'job_title': 'Data Analyst', 'employer_name': n, 'job_id': n} for n in ('Tesla Motors, Inc.', 'Teslatech')]
        with override_settings(JSEARCH_API_KEY='k'), patch('jobs.job_search.requests.get', return_value=reply(tesla)) as get:
            r = self.client.get(reverse('find_jobs_search'), {'keywords': 'data analyst', 'date': 'all', 'companies': 'Stripe'}).json()
            get.assert_not_called()  # Trackr has all of Stripe's jobs
            self.assertEqual(len(r['jobs']), 1)
            r = self.client.get(reverse('find_jobs_search'), {'keywords': 'data analyst', 'date': 'all', 'companies': 'Tesla'}).json()
        self.assertEqual([j['company'] for j in r['jobs']], ['Tesla Motors, Inc.'])
        self.assertIn('at Tesla', get.call_args_list[0].kwargs['params']['query'])
        self.assertIn('choose a company', self.client.get(reverse('find_jobs_search'), {'keywords': ''}).json()['error'])

    def tesla(self, keywords, titles, field=()):
        """Search Tesla, where JSearch gives `titles`, or `field` to the narrower second search."""
        def answer(url, params=None, **kwargs):
            self.asked.append(params['query'])
            found = field if params['query'].startswith('data at') and keywords != 'data' else titles
            return reply([{**JOB, 'job_id': t, 'job_title': t, 'employer_name': 'Tesla', 'job_description': 'Know Kafka. Keep data safe.'} for t in found])
        self.asked = []
        cache.clear()
        with override_settings(JSEARCH_API_KEY='k'), patch('jobs.job_search.requests.get', side_effect=answer):
            r = self.client.get(reverse('find_jobs_search'), {'keywords': keywords, 'date': 'all', 'companies': 'Tesla'}).json()
        self.assertEqual(r['elsewhere'], 'Tesla')
        return [(j['title'], j.get('related', False)) for j in r['jobs']]

    def test_company_lookup_stays_in_the_field(self):
        wrong = ['Process Engineer, High Purity Lithium', 'Field Service Technician']
        self.assertEqual(self.tesla('data engineer', wrong, wrong), [])
        self.assertEqual(self.tesla('data engineer', [*wrong, 'Data Engineer, Quality'], ['Data Scientist', 'Analytics Engineer', *wrong]),
                         [('Data Engineer, Quality', False), ('Data Scientist', True), ('Analytics Engineer', True)])
        self.assertIn('data at Tesla via linkedin', self.asked)
        self.assertEqual(self.tesla('data', ['Data Engineer', *wrong]), [('Data Engineer', False)])
        self.assertEqual(self.tesla('engineer', wrong), [(wrong[0], False)])
        self.assertEqual(self.tesla('kafka', ['Platform Developer']), [('Platform Developer', True)])

    def test_jobs_only_on_job_boards(self):
        def job(title, link, **extra):
            return {**JOB, 'job_id': title + link, 'job_title': title, 'employer_name': 'Tesla', 'job_apply_link': link, 'apply_options': [], **extra}
        copy, original = 'https://us.jobrapido.com/1', 'https://www.linkedin.com/jobs/view/1'
        found = [job('Data Engineer, Manufacturing Quality', copy), job('Data Engineer, Manufacturing Quality', copy + '2'),
                 job('Sr. Data Engineer, Optimus', copy), job('Sr. Data Engineer, Optimus', original),
                 job('Data Engineer', copy, employer_name='JobVerse'), job('Welder', copy)]
        with override_settings(JSEARCH_API_KEY='k'), patch('jobs.job_search.requests.get', return_value=reply(found)):
            r = self.client.get(reverse('find_jobs_search'), {'keywords': 'data engineer', 'date': 'all', 'companies': 'Tesla'}).json()
            usual = self.client.get(reverse('find_jobs_search'), {'keywords': 'zzz', 'date': 'all'}).json()
        self.assertEqual([(j['title'], j['link'], j.get('seen_on')) for j in r['jobs']],
                         [('Sr. Data Engineer, Optimus', original, None), ('Data Engineer, Manufacturing Quality', '', 'jobrapido.com')])
        self.assertEqual(r['other_boards'], [])
        self.assertTrue(all(j['link'] for j in usual['jobs']))  # an ordinary search still leaves them out
        self.assertEqual(len(usual['other_boards']), 5)

    def test_who_reads_workday(self):
        Board.objects.update(next_check=None)
        sources = lambda: {b.source for b in boards._due()}
        with patch('jobs.boards.connection', Mock(vendor='postgresql')):
            self.assertNotIn('workday', sources())
            self.assertEqual(boards.progress()['total'], len(LIST) - 1)
            with override_settings(COLLECT_WORKDAY=True):
                self.assertIn('workday', sources())
        with override_settings(COLLECT_LIVE=True):
            self.assertEqual(sources(), {'workday'})
            # The live site keeps its own list, so nothing is added or removed from here.
            with patch('jobs.boards.sync_list') as sync, patch('jobs.boards._run') as run, patch('jobs.boards._fill'):
                boards.collect()
            sync.assert_not_called()
            self.assertEqual([b.source for b in run.call_args_list[0].args[0]], ['workday'])

    def test_save_is_retried_when_the_connection_drops(self):
        board = Board.objects.get(source='lever')
        saves = Mock(side_effect=[boards.OperationalError('gone'), None])
        with patch('jobs.boards._read_all', side_effect=lambda rows, results, full: (results.put((rows[0], ('', [], True))), results.put(None))), \
                patch('jobs.boards._save', saves), patch('jobs.boards.connection') as connection:
            boards._run([board])
        self.assertEqual((saves.call_count, connection.close.call_count), (2, 1))

    def test_company_suggestions(self):
        Board.objects.create(source='lever', slug='stripe2', name='stripe', job_count=5)
        find = lambda q: self.client.get(reverse('find_jobs_companies'), {'q': q}).json()['companies']
        self.assertEqual(find('str'), [{'name': 'Stripe', 'jobs': 7}])
        self.assertEqual(find('s'), [])

    def test_sorts(self):
        self.assertEqual(self.names(sort='new')[0], ('Data Analyst', 'Tiny Co'))
        Resume.objects.create(user=self.user, filename='r.pdf', text='Built dashboards', years=0)
        self.assertEqual(len(self.names(sort='match')), 3)
        self.assertEqual(self.names(sort='match')[-1], ('Data Analyst', 'Acme'))  # nothing to compare yet

    def test_joins_jsearch_without_repeats(self):
        extra = [{**JOB, 'job_title': 'Data Analyst', 'employer_name': 'Stripe'}, {**JOB, 'job_id': '2', 'job_title': 'Data Analyst', 'employer_name': 'Zed'}]
        self.assertEqual([c for _, c in self.names(jsearch=extra)], ['Stripe', 'Tiny Co', 'Acme', 'Zed'])

    def test_pages_then_jsearch(self):
        with patch('jobs.boards.PAGE', 2):
            one = self.search()
            two = self.search(cursor=one['cursor'])
        self.assertEqual((one['total'], one['cursor'], len(one['jobs'])), (3, 'trackr:2:', 2))
        self.assertEqual((two['cursor'], two['jobs'][0]['company']), ('', 'Acme'))

    def test_works_when_jsearch_does_not(self):
        r = self.client.get(reverse('find_jobs_search'), {'keywords': 'data analyst'}).json()
        self.assertEqual(len(r['jobs']), 3)
        self.assertIn('not set up', r['notice'])

    def test_countries(self):
        for text, hint, codes in (
                ('San Francisco, CA', '', ',us,'), ('Toronto, ON, CA', '', ',ca,'), ('Berlin, DE', '', ',de,'), ('Bangalore, IN', '', ',in,'),
                ('London, KY', '', ',us,'), ('Paris; New York', '', ',fr,us,'), ('Remote', '', ''), ('Remote - US', '', ',us,'),
                ('Remote', 'GB', ',gb,'), ('Store 214', '', '?'), ('Springfield', '', ',us,'), ('', '', ''), ('Warsaw, Poland', '', ',xx,'),
                ('Olathe KS', '', ',us,'), ('US CA Santa Clara', '', ',us,'), ('IN Pune', '', ',in,'), ('Dayton Main Campus', '', ',us,'),
                ('Fort Worth', '', ',us,'), ('In-Office', '', ''), ('Porto', '', ',xx,'), ('2 Locations', '', '')):
            self.assertEqual(countries_in(text, hint), codes, text)

    def test_list_file(self):
        rows = (boards.Path(boards.__file__).parent / 'boards.txt').read_text().splitlines()
        self.assertTrue(all(r.startswith('#') or (len(r.split()) >= 2 and r.split()[0] in feeds.READERS) for r in rows))
        self.assertTrue(all(len(r.split()[1].split('/')) == 3 for r in rows if r.startswith('workday ')))


class DailyFileTests(Collected):
    """Jobs added from Stapply's daily file, on top of the ones Trackr collected."""
    BASE = 'https://storage.stapply.ai/jobs/v1/'

    def setUp(self):
        super().setUp()
        self.parts = {'tesla': [self.row()]}
        self.edition = 1
        self.asked = []

    def row(self, title='Data Analyst, Manufacturing Quality', company='Tesla', number='T1', **more):
        return {'url': f'https://www.tesla.com/careers/search/job/{number}', 'title': title, 'company': company, 'ats_id': number,
                'location': 'Fremont, California', 'country_iso': 'US', 'posted_at': ago(2), 'is_stale': False, 'is_remote': None,
                'description': '<p>Requirements</p><ul><li>SQL and Python</li><li>3 years of experience</li></ul>', **more}

    def update(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        files = {}
        for part, rows in self.parts.items():
            out = io.BytesIO()
            pq.write_table(pa.Table.from_pylist(rows), out)
            files[f'{self.BASE}{part}/jobs.parquet'] = out.getvalue()

        def get(url, headers=None, **kwargs):
            r = Mock(status_code=200, headers={'ETag': str(self.edition)})
            r.__enter__, r.__exit__ = Mock(return_value=r), Mock(return_value=False)
            if url.endswith('manifest.json'):
                r.json.return_value = {'generated_at': f'2026-12-3{self.edition}', 'by_ats': {
                    p: {'parquet': f'{self.BASE}{p}/jobs.parquet', 'parquet_size_bytes': len(files[f'{self.BASE}{p}/jobs.parquet']),
                        'parquet_sha256': f'{p}{self.edition}'} for p in self.parts}}
            else:
                self.asked.append(url)
                start, end = map(int, headers['Range'][6:].split('-'))
                r.status_code, r.content = 206, files[url][start:end + 1]
            return r

        with patch('jobs.stapply.requests.get', get), patch('jobs.stapply.requests.Session', return_value=Mock(get=get)):
            stapply.update()
        self.edition += 1

    def file_jobs(self):
        return sorted(BoardJob.objects.filter(board__source='stapply').values_list('title', flat=True))

    def test_adds_a_missing_company(self):
        self.update()
        job = next(j for j in self.search()['jobs'] if j['company'] == 'Tesla')
        self.assertEqual((job['link'], job['platform'], job['partial']), ('https://www.tesla.com/careers/search/job/T1', 'Company site', False))
        self.assertIn('SQL and Python', job['description'])
        self.assertIn('SQL', job['needs']['required'] + job['needs']['preferred'])
        self.assertEqual(job['needs']['years'], 3)
        self.assertFalse(job['partial'] and self.job('stapply').text.description)
        self.assertIn('Tesla', [c['name'] for c in boards.companies('tes')])

    def test_descriptions_can_be_left_out_and_added_later(self):
        with override_settings(JOB_FILE_TEXT=False):
            self.update()
        job = self.job('stapply')
        self.assertEqual((job.text.description, job.text.needs['years']), ('', 3))
        self.edition = 1  # the same file
        self.update()
        again = self.job('stapply')
        self.assertEqual((again.pk, again.text.needs['years']), (job.pk, 3))
        self.assertIn('SQL and Python', again.text.description)

    def test_locations_are_tidied(self):
        self.parts['tesla'] = [self.row('A', number='1', location='Sheboygan, WI, us, Hybrid'), self.row('B', number='2', location='Austin, TX | Reno, NV'),
                               self.row('C', number='3', location='Columbus, OH, USA')]
        self.update()
        self.assertEqual(list(BoardJob.objects.filter(board__source='stapply').order_by('title').values_list('location', flat=True)),
                         ['Sheboygan, WI', 'Austin, TX; Reno, NV', 'Columbus, OH, USA'])

    def test_own_jobs_win(self):
        own = self.job('workday', title='Data Analyst')
        self.parts = {'workday': [self.row(own.title, 'Another Name Inc', 'x/1', url=own.url, location='Elsewhere, TX'),
                                  self.row('Data Analyst II', own.board.name, 'x/2', url=own.url + '2')],
                      'tesla': [self.row(own.title.upper(), own.board.name, location=own.location)]}
        self.update()
        self.assertEqual(self.file_jobs(), ['Data Analyst II'])

    def test_leaves_out_closed_old_and_foreign(self):
        self.parts['tesla'] += [self.row('Stale', number='2', is_stale=True), self.row('Old', number='3', posted_at=ago(90)),
                                self.row('Abroad', number='4', location='Bogota, CO', country_iso='CO'),
                                self.row('Berlin', number='5', location='Berlin', country_iso='DE'),
                                self.row('Undated', number='6', posted_at=None),
                                self.row('Both', number='7', location='Berlin, Germany | Austin, TX', country_iso='DE')]
        self.update()
        self.assertEqual(self.file_jobs(), ['Both', 'Data Analyst, Manufacturing Quality', 'Undated'])

    def test_next_edition(self):
        self.update()
        pk = self.job('stapply').pk
        self.parts['tesla'] = [self.row(location='Austin, Texas'), self.row('Data Analyst, Energy', number='T2', posted_at=None)]
        self.update()
        job = self.job('stapply', job_id='T1')
        self.assertEqual((job.pk, job.location), (pk, 'Austin, Texas'))
        self.assertEqual(self.job('stapply', job_id='T2').posted, date.today())
        self.parts['tesla'] = [self.row('Data Analyst, Energy', number='T2', posted_at=None)]
        self.update()
        self.assertEqual(self.file_jobs(), ['Data Analyst, Energy'])
        self.assertEqual(self.job('stapply').posted, date.today())

    def test_undated_jobs_use_the_day_they_were_first_seen(self):
        self.assertEqual(stapply._first_seen('01a2c653-1833-7835-974d-a498b96583eb'), date(2026, 12, 30))
        self.assertIsNone(stapply._first_seen('not one'))

    def test_unchanged_part_is_not_read_again(self):
        self.update()
        self.edition, self.asked = 1, []
        self.update()
        self.assertEqual(self.asked, [])

    def test_own_list_leaves_file_jobs_alone(self):
        self.update()
        boards.sync_list()
        self.assertEqual(len(self.file_jobs()), 1)
        self.assertFalse(boards._ours().filter(source='stapply').exists())

    def test_limit(self):
        self.parts['tesla'] += [self.row('Data Analyst B', number='2'), self.row('Data Analyst C', number='3')]
        with override_settings(JOB_FILE_LIMIT=2):
            self.update()
        self.assertEqual(len(self.file_jobs()), 2)

    def test_when_the_file_cannot_be_read(self):
        self.update()
        with patch('jobs.stapply.requests.get', side_effect=requests.ConnectionError):
            stapply.update()
        self.assertEqual(len(self.file_jobs()), 1)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class TrackTests(TestCase):
    """Saving a job from the popup on Find jobs."""

    def setUp(self):
        self.user = User.objects.create_user('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)
        Resume.objects.create(user=self.user, filename='usual.pdf', text='SQL', file=SimpleUploadedFile('usual.pdf', b'usual'))

    def track(self, choice, **more):
        return self.client.post(reverse('find_jobs_track'), {'choice': choice, 'id': 'ashby-1', 'job_link': 'https://x.com/1?utm_source=a', 'job_title': 'Data Engineer',
                                                             'company': 'Tesla', 'location': 'Fremont', 'employment_type': 'full_time', **more})

    def attached(self):
        app = JobApplication.objects.get(user=self.user)
        return app.resume.read() if app.resume else None

    def test_usual_resume(self):
        data = self.track('saved').json()
        app = JobApplication.objects.get()
        self.assertEqual((data['note'], data['url']), ('Saved with usual.pdf.', reverse('application_detail', args=[app.pk])))
        self.assertEqual((app.job_title, app.company, app.job_link, app.status, self.attached()), ('Data Engineer', 'Tesla', 'https://x.com/1', 'applied', b'usual'))

    def test_another_kept_resume(self):
        other = Resume.objects.create(user=self.user, filename='other.pdf', text='', file=SimpleUploadedFile('other.pdf', b'other'))
        self.assertEqual(self.track('saved', resume_id=other.pk).json()['note'], 'Saved with other.pdf.')
        self.assertEqual(self.attached(), b'other')

    def test_new_resume_leaves_the_usual_one(self):
        self.assertEqual(self.track('new', resume=SimpleUploadedFile('new.pdf', b'new')).json()['note'], 'Saved with new.pdf.')
        self.assertEqual((self.attached(), Resume.objects.get().filename), (b'new', 'usual.pdf'))

    def test_tailored_resume(self):
        key = views._job_key('https://x.com/1')
        TailoredResume.objects.create(user=self.user, job_key=key, filename='t.pdf', text='', file=SimpleUploadedFile('t.pdf', b'tailored'))
        self.track('tailored')
        self.assertEqual(self.attached(), b'tailored')

    def test_no_resume_and_no_repeats(self):
        self.assertEqual(self.track('none').json()['note'], 'Saved without a resume.')
        self.assertIsNone(self.attached())
        self.assertTrue(self.track('saved').json()['tracked'])
        self.assertEqual(JobApplication.objects.count(), 1)

    def test_bad_files(self):
        for more in ({}, {'resume': SimpleUploadedFile('a.exe', b'x')}):
            self.assertEqual(self.track('new', **more).status_code, 400)
        self.assertFalse(JobApplication.objects.exists())

    def test_long_values_are_cut(self):
        self.track('none', job_title='x' * 400, location='y' * 900)
        self.assertEqual(len(JobApplication.objects.get().location), 200)


GOT_IT = "Hi, thanks for applying to {c}! We've received your application for the {t} role. If you are not selected, we'll let you know."
NO = 'Hi, thank you for applying to the {t} role at {c}. Unfortunately, we will not be moving forward with your application.'


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class MailTests(TestCase):
    """Applications and rejections found in email."""

    def setUp(self):
        self.user = User.objects.create_user('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)
        self.n = 0

    def send(self, text, company='Amazon', title='Data Engineer', days=0, subject='Your application', **more):
        self.n += 1
        return mail.receive(self.user, {'id': f'm{self.n}', 'from': f'{company} Careers <no-reply@greenhouse-mail.io>', 'subject': subject,
                                        'text': text.format(c=company, t=title), 'day': str(date.today() - timedelta(days=days)), **more})

    def track(self, title='Data Engineer', company='Amazon', days=0, **more):
        return JobApplication.objects.create(user=self.user, job_title=title, company=company, applied_date=date.today() - timedelta(days=days), **more)

    def apps(self):
        return sorted(JobApplication.objects.values_list('job_title', 'company', 'status'))

    def act(self, action, **more):
        return self.client.post(reverse('email_tracking'), {'action': action, **more}, follow=True)

    def test_reads_emails(self):
        for subject, sender, text, kind, title, company in [
            ('Shaheer, your application was sent to Amazon', 'LinkedIn <jobs-noreply@linkedin.com>', 'Your application was sent to Amazon\n\nBI Engineer II\nAmazon\nBellevue, WA', 'applied', 'BI Engineer II', 'Amazon'),
            ('Indeed Application: Data Analyst', 'Indeed Apply <x@indeed.com>', 'The following items were sent to Tarro. Good luck!', 'applied', 'Data Analyst', 'Tarro'),
            ('Thank you', 'nvidia@myworkday.com', 'We have received your application for the position of Senior Data Engineer - JR1998877. Unfortunately, only those selected will be contacted.', 'applied', 'Senior Data Engineer', 'Nvidia'),
            ('Update', 'Datadog Recruiting <no-reply@datadoghq.com>', 'Thank you for applying to the Deal Desk Analyst position. We have decided to move forward with other candidates.', 'rejected', 'Deal Desk Analyst', 'Datadog'),
            ('Tesla Update', 'Tesla <x@tesla.com>', "While we won't be moving forward with your application for Data Engineer, Quality at this time, if you see another role please apply.", 'rejected', 'Data Engineer, Quality', 'Tesla'),
            ('An update', 'OpenAI <x@ashbyhq.com>', '<html><style>p{}</style><p>Thanks for applying for the Analytics Engineer role at OpenAI.</p><p>We decided not to proceed.</p></html>', 'rejected', 'Analytics Engineer', 'OpenAI'),
        ]:
            found = mail.read(subject, sender, text)
            self.assertEqual((found['kind'], found['title'], found['companies'][0]), (kind, title, company), subject)

    def test_ignores_other_emails(self):
        for subject, text in [('Lunch?', 'Are you free?'), ('Finish your application to Meta', 'Complete your application for Data Engineer.'),
                              ('30 new jobs for you', 'You applied to similar jobs.'), ('Your credit card application', 'We received your application. Unfortunately we are unable to offer you this card.'),
                              ('Interview', 'We would like to interview you for the Data Analyst role.')]:
            self.assertIsNone(mail.read(subject, 'X <x@x.com>', text), subject)

    def test_adds_what_is_not_tracked(self):
        self.assertEqual(self.send(GOT_IT).result, 'added')
        app = JobApplication.objects.get()
        self.assertEqual((app.job_title, app.company, app.from_email, bool(app.resume)), ('Data Engineer', 'Amazon', True, False))
        self.assertContains(self.client.get(reverse('application_list')), 'From email')
        self.send(GOT_IT, subject='Another confirmation')
        self.assertEqual(len(self.apps()), 1)

    def test_already_tracked(self):
        self.track('Data Engineer II')
        self.track('Data Analyst')
        self.send(GOT_IT)
        self.assertEqual(len(self.apps()), 2)
        self.assertEqual(MailEvent.objects.get().application.job_title, 'Data Engineer II')

    def test_another_job_at_the_same_company(self):
        self.track('Data Analyst')
        self.send(GOT_IT)
        self.assertEqual([t for t, *_ in self.apps()], ['Data Analyst', 'Data Engineer'])

    def test_no_title_uses_the_job_that_was_opened(self):
        self.client.post(reverse('find_jobs_applied'), json.dumps({'job_title': 'Data Engineer, Trade', 'company': 'Amazon', 'job_link': 'https://x.com/9'}), content_type='application/json')
        self.send('Thank you for applying to Amazon.')
        app = JobApplication.objects.get()
        self.assertEqual((app.job_title, app.job_link, app.title_missing), ('Data Engineer, Trade', 'https://x.com/9', False))

    def test_no_title_at_all(self):
        self.send('Thank you for applying to Amazon.')
        app = JobApplication.objects.get()
        self.assertEqual((app.job_title, app.title_missing), (mail.NO_TITLE, True))
        self.assertContains(self.client.get(reverse('application_list')), 'Add the job title')
        self.client.post(reverse('edit_application', args=[app.pk]), {'job_title': 'Analyst', 'company': 'Amazon', 'status': 'applied', 'applied_date': date.today()})
        self.assertFalse(JobApplication.objects.get().title_missing)

    def test_details_come_from_the_collection(self):
        board = Board.objects.create(source='ashby', slug='amazon', name='Amazon')
        for n, title in enumerate(['Data Engineer', 'Data Engineer, Ads']):
            BoardJob.objects.create(board=board, job_id=n, title=title, url=f'https://amazon.jobs/{n}', location='Austin, TX', digest='')
        self.send(GOT_IT)
        self.assertEqual(JobApplication.objects.get().job_link, 'https://amazon.jobs/0')

    def test_tracking_it_later_makes_one(self):
        self.send(GOT_IT, days=1)
        Resume.objects.create(user=self.user, filename='r.pdf', text='', file=SimpleUploadedFile('r.pdf', b'r'))
        self.client.post(reverse('find_jobs_track'), {'choice': 'saved', 'job_title': 'Data Engineer', 'company': 'Amazon', 'job_link': 'https://x.com/1'})
        app = JobApplication.objects.get()
        self.assertEqual((app.from_email, bool(app.resume), app.applied_date), (False, True, date.today() - timedelta(days=1)))
        self.assertEqual(MailEvent.objects.get().application, app)

    def test_tracking_a_different_job_keeps_both(self):
        self.send(GOT_IT)
        self.client.post(reverse('find_jobs_track'), {'choice': 'none', 'job_title': 'Data Analyst', 'company': 'Amazon'})
        self.assertEqual(len(self.apps()), 2)

    def test_rejection_and_undo(self):
        self.track(days=20, status='screening')
        self.track('Data Analyst', days=5)
        self.send(NO)
        self.assertEqual([s for *_, s in self.apps()], ['applied', 'rejected'])
        self.act('undo', event=MailEvent.objects.get().pk)
        self.assertEqual([s for *_, s in self.apps()], ['applied', 'screening'])

    def test_rejection_that_is_not_clear_asks(self):
        self.track('Data Analyst')
        self.track('Data Scientist')
        self.send('Thank you for applying to Amazon. Unfortunately, we have decided to pursue other candidates.')
        self.assertEqual({s for *_, s in self.apps()}, {'applied'})
        self.assertContains(self.client.get(reverse('application_list')), '1 email to check')
        event, app = MailEvent.objects.get(), JobApplication.objects.get(job_title='Data Scientist')
        self.assertContains(self.client.get(reverse('email_tracking')), 'Which application was it?')
        self.act('choose', event=event.pk, application=app.pk)
        self.assertEqual(self.apps(), [('Data Analyst', 'Amazon', 'applied'), ('Data Scientist', 'Amazon', 'rejected')])

    def test_rejection_with_a_shorter_title(self):
        self.track('Data Engineer, Trade and Compliance Platform')
        self.track('Data Analyst')
        self.send(NO)
        self.assertEqual([s for *_, s in self.apps()], ['applied', 'rejected'])

    def test_same_email_twice(self):
        self.send(GOT_IT)
        self.act('undo', event=MailEvent.objects.get().pk)
        self.n = 0
        self.send(GOT_IT)
        self.assertEqual(self.apps(), [])

    def test_rejection_for_a_job_that_is_not_tracked(self):
        board = Board.objects.create(source='ashby', slug='amazon', name='Amazon')
        BoardJob.objects.create(board=board, job_id='1', title='Data Engineer', url='https://amazon.jobs/1', location='Austin, TX', pay='$100k', digest='')
        self.track('Data Analyst')
        self.track(company='Meta')
        self.send(NO)
        self.assertEqual(self.apps(), [('Data Analyst', 'Amazon', 'applied'), ('Data Engineer', 'Amazon', 'rejected'), ('Data Engineer', 'Meta', 'applied')])
        app = JobApplication.objects.get(status='rejected')
        self.assertEqual((app.job_link, app.location, app.salary_range), ('https://amazon.jobs/1', 'Austin, TX', '$100k'))
        self.send(NO, subject='The same again')
        self.send('Thank you for applying to Amazon. Unfortunately, we have decided to pursue other candidates.', subject='And again')
        self.assertEqual([s for *_, s in self.apps()].count('rejected'), 1)
        self.assertEqual(JobApplication.objects.count(), 3)
        self.act('undo', event=MailEvent.objects.get(result='added').pk)
        self.assertEqual(JobApplication.objects.count(), 2)

    def test_rejection_with_no_title_or_application(self):
        self.send('Thank you for applying to Amazon. Unfortunately, we have decided to pursue other candidates.')
        self.assertEqual(self.apps(), [(mail.NO_TITLE, 'Amazon', 'rejected')])

    def test_earlier_questions_are_settled(self):
        self.track('Data Analyst', company='Tesla')
        for n, (title, company) in enumerate([('Logistics Analyst, Ocean', 'Tesla'), ('Data Analyst', 'Tesla'), ('', 'Tesla')]):
            MailEvent.objects.create(user=self.user, message_id=f'q{n}', kind='rejected', company=company, title=title, day=date.today(), result='choose')
        MailEvent.objects.create(user=self.user, message_id='old', kind='rejected', company='Uber', title='Planner', day=date.today() - timedelta(days=9), result='unmatched')
        mail.settle(self.user, date.today())
        self.assertEqual(self.apps(), [('Data Analyst', 'Tesla', 'rejected'), ('Logistics Analyst, Ocean', 'Tesla', 'rejected')])
        self.assertEqual(MailEvent.objects.filter(result='choose').count(), 1)

    def test_mailing_system_is_not_the_company(self):
        found = mail.read('Thank you', 'ADP Opportunities <no-reply@adp.com>', 'Thank you for applying. We received your application.')
        self.assertEqual(found['companies'], [])

    def test_other_peoples_events(self):
        self.send(GOT_IT)
        self.client.force_login(User.objects.create_user('b', 'b@example.com', 'pw'))
        self.act('undo', event=MailEvent.objects.get().pk)
        self.assertEqual(len(self.apps()), 1)


class Google:
    """Stands in for Google's sign-in and Gmail."""

    def __init__(self):
        self.messages, self.scope, self.refuse, self.status, self.asked = {}, gmail.SCOPE, '', 200, []

    def add(self, number, text, days=0, sender='Amazon <a@amazon.jobs>', kind='text/plain'):
        import base64
        self.messages[number] = {'internalDate': str(int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp() * 1000)), 'days': days, 'payload': {
            'mimeType': 'multipart/alternative', 'headers': [{'name': 'From', 'value': sender}, {'name': 'Subject', 'value': 'Your application'}],
            'parts': [{'mimeType': kind, 'body': {'data': base64.urlsafe_b64encode(text.encode()).decode().rstrip('=')}}]}}

    def answer(self, body, status=200):
        return Mock(status_code=status, text=json.dumps(body), json=lambda: body)

    def post(self, url, data=None, **kwargs):
        self.asked.append((url, data))
        if self.refuse:
            return self.answer({'error': self.refuse}, 400)
        return self.answer({'access_token': 'short', 'refresh_token': 'long-lived', 'scope': self.scope})

    def get(self, url, params=None, **kwargs):
        self.asked.append((url, params))
        if self.status != 200:
            return self.answer({'error': {'status': 'accessNotConfigured'}}, self.status)
        if url.endswith('/profile'):
            return self.answer({'emailAddress': 'me@gmail.com'})
        if url.endswith('/messages'):
            after = int(params['q'].split('after:')[1].split()[0]) * 1000
            every = [n for n, m in self.messages.items() if int(m['internalDate']) >= after]
            at = int(params.get('pageToken', 0))
            more = {'nextPageToken': str(at + params['maxResults'])} if at + params['maxResults'] < len(every) else {}
            return self.answer({'messages': [{'id': n} for n in every[at:at + params['maxResults']]], **more})
        return self.answer(self.messages[url.rsplit('/', 1)[1]])


@override_settings(GMAIL_CLIENT_ID='id', GMAIL_CLIENT_SECRET='secret')
class GmailTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)
        self.google = Google()
        for name in ('get', 'post'):
            patcher = patch(f'jobs.gmail.requests.{name}', getattr(self.google, name))
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch('jobs.gmail.time.sleep')
        patcher.start()
        self.addCleanup(patcher.stop)

    def connect(self, **answer):
        from urllib.parse import parse_qs, urlparse
        self.asked = parse_qs(urlparse(self.client.post(reverse('email_tracking'), {'action': 'connect'}).url).query)
        return self.client.get(reverse('email_connected'), {'state': self.asked['state'][0], 'code': 'c', **answer}, follow=True)

    def test_privacy_page_is_public(self):
        self.client.logout()
        self.assertContains(self.client.get(reverse('privacy')), 'read-only')

    def test_connects(self):
        self.assertContains(self.connect(), 'me@gmail.com')
        self.assertEqual((self.asked['scope'], self.asked['access_type'], self.asked['redirect_uri']),
                         ([gmail.SCOPE], ['offline'], ['http://testserver/email/connected/']))
        self.assertNotIn('long-lived', MailConnection.objects.get().key)

    def test_not_connected(self):
        self.assertContains(self.connect(code=''), 'permission was not given')
        self.assertContains(self.connect(state='wrong'), 'Try again')
        self.google.scope = 'openid'
        self.assertContains(self.connect(), 'needs permission to read')
        self.google.scope, self.google.status = gmail.SCOPE, 403
        self.assertContains(self.connect(), 'Gmail API is turned off')
        self.assertFalse(MailConnection.objects.exists())

    def test_reads_from_the_day_it_was_connected(self):
        JobApplication.objects.create(user=self.user, job_title='Data Engineer', company='Meta', applied_date=date.today() - timedelta(days=50))
        self.google.add('new', GOT_IT.format(c='Stripe', t='Data Analyst'), sender='Stripe <x@stripe.com>')
        self.google.add('html', '<p>' + NO.format(c='Meta', t='Data Engineer') + '</p>', sender='Meta <x@meta.com>', kind='text/html')
        self.google.add('old', NO.format(c='Uber', t='Data Engineer'), days=2, sender='Uber <x@uber.com>')
        self.connect()
        gmail.read_due()
        self.assertEqual(sorted(JobApplication.objects.values_list('company', 'status')), [('Meta', 'rejected'), ('Stripe', 'applied')])
        connection = MailConnection.objects.get()
        self.assertEqual((connection.problem, connection.busy_until), ('', None))
        self.google.asked = []
        gmail.read_due()
        self.assertEqual(self.google.asked, [])  # not due for another 15 minutes
        self.assertContains(self.client.get(reverse('email_tracking')), 'Last checked')

    def test_undo_everything_older(self):
        self.connect()
        for n, (company, days) in enumerate([('Uber', 40), ('Tesla', 90), ('Meta', 0)]):
            if company == 'Tesla':
                JobApplication.objects.create(user=self.user, job_title='Data Engineer', company='Tesla', applied_date=date.today() - timedelta(days=99))
            mail.receive(self.user, {'id': str(n), 'from': f'{company} <x@{company}.com>', 'subject': 'Update', 'text': NO.format(c=company, t='Data Engineer'),
                                     'day': str(date.today() - timedelta(days=days))})
        kept = mail.receive(self.user, {'id': 'k', 'from': 'Sony <x@sony.com>', 'subject': 'Update', 'text': NO.format(c='Sony', t='Planner'),
                                        'day': str(date.today() - timedelta(days=5))}).application
        kept.resume = 'r.pdf'
        kept.save()
        self.assertContains(self.client.get(reverse('email_tracking')), 'Undo 2 from before')
        self.client.post(reverse('email_tracking'), {'action': 'undo_older'})
        self.assertEqual(sorted(JobApplication.objects.values_list('company', 'status')), [('Meta', 'rejected'), ('Sony', 'rejected'), ('Tesla', 'applied')])
        self.assertNotContains(self.client.get(reverse('email_tracking')), 'from before')

    def test_passing_problem_is_tried_again(self):
        self.connect()
        self.google.status = 500
        gmail.read_due()
        connection = MailConnection.objects.get()
        self.assertEqual((connection.checked_at, connection.lost), (None, False))
        self.google.status = 200
        self.google.add('new', GOT_IT.format(c='Amazon', t='Data Analyst'))
        gmail.read_due()
        self.assertEqual((JobApplication.objects.count(), MailConnection.objects.get().problem), (1, ''))

    def test_told_to_slow_down(self):
        self.connect()
        self.google.status = 429
        gmail.read_due()
        self.assertContains(self.client.get(reverse('email_tracking')), 'It carries on by itself')

    def test_lost_permission(self):
        self.connect()
        self.google.refuse = 'invalid_grant'
        gmail.read_due()
        self.assertContains(self.client.get(reverse('email_tracking')), 'Connect it again')
        self.google.asked = []
        gmail.read_due()
        self.assertEqual(self.google.asked, [])
        self.google.refuse = ''
        self.connect()
        self.assertFalse(MailConnection.objects.get().lost)

    def test_one_reader_at_a_time(self):
        self.connect()
        MailConnection.objects.update(busy_until=datetime.now(timezone.utc) + timedelta(minutes=5))
        self.google.asked = []
        gmail.read_due()
        self.assertEqual(self.google.asked, [])

    def test_disconnect(self):
        self.connect()
        self.client.post(reverse('email_tracking'), {'action': 'disconnect'})
        self.assertFalse(MailConnection.objects.exists())
        self.assertEqual(self.google.asked[-1], ('https://oauth2.googleapis.com/revoke', {'token': 'long-lived'}))


def picture(colour=(0, 83, 226, 255), mark=(255, 194, 32, 255), size=180, kind='PNG', box=.3):
    """A square with a smaller one in the middle, like a logo on its background."""
    import io
    from PIL import Image
    im = Image.new('RGBA', (size, size), colour)
    im.paste(mark, tuple(int(size * x) for x in (box, box, 1 - box, 1 - box)))
    out = io.BytesIO()
    (im if kind == 'PNG' else im.convert('RGB')).save(out, kind)
    return out.getvalue()


CLEAR = (0, 0, 0, 0)


class SiteIconTests(TestCase):
    def setUp(self):
        self.pages, self.asked = {}, []
        self.hosts = {}
        site_icon._robots.clear()
        for name, value in (('requests.get', self.get), ('socket.getaddrinfo', lambda host, *a, **k: [(0, 0, 0, '', (self.hosts.get(host, '93.184.216.34'), 0))])):
            patcher = patch(f'jobs.site_icon.{name}', value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, url, **kwargs):
        self.asked.append(url)
        body = self.pages.get(url)
        r = Mock(status_code=200 if body is not None else 404, is_redirect=isinstance(body, tuple), headers={'Location': body[0]} if isinstance(body, tuple) else {})
        r.iter_content = lambda n: [body.encode() if isinstance(body, str) else body or b'']
        r.__enter__, r.__exit__ = Mock(return_value=r), Mock(return_value=False)
        return r

    def site(self, head='', title='Walmart | Save Money', domain='walmart.com', **files):
        self.pages[f'https://{domain}/'] = f'<html><head><title>{title}</title>{head}</head></html>'
        self.pages.update({f'https://{domain}/{name}.png': data for name, data in files.items()})

    def corner(self, image):
        import io
        from PIL import Image
        return Image.open(io.BytesIO(image)).convert('RGB').getpixel((3, 3))

    def near(self, a, b):
        self.assertTrue(all(abs(x - y) < 12 for x, y in zip(a, b)), (a, b))

    def test_prefers_the_icon_with_its_background(self):
        self.site('<link rel="icon" sizes="192x192" href="/spark.png"><link rel="apple-touch-icon" href="/touch.png">',
                  spark=picture(CLEAR), touch=picture())
        image = site_icon.icon('walmart', 'walmart.com')
        self.near(self.corner(image), (0, 83, 226))

    def test_backgrounds(self):
        self.near(self.corner(site_icon.tidy(picture(CLEAR, (200, 0, 0, 255)))), (255, 255, 255))
        white = picture(CLEAR, (255, 255, 255, 255))
        self.assertIsNone(site_icon.tidy(white))  # it couldn't be seen
        self.assertIsNone(site_icon.tidy(white, '#fff'))
        self.near(self.corner(site_icon.tidy(white, '#0053e2')), (0, 83, 226))

    def test_bad_pictures(self):
        for data in (picture(size=32), picture((9, 9, 9, 255), (9, 9, 9, 255)), picture(CLEAR, CLEAR), b'<svg></svg>', b'', picture()[:200]):
            self.assertIsNone(site_icon.tidy(data))

    def test_somebody_elses_website(self):
        self.site(domain='apex.com', title='Apex Trucks', **{'apple-touch-icon': picture()})
        self.assertIsNone(site_icon.icon('uline', 'apex.com'))
        self.assertIsNone(site_icon.icon('apexsystems', 'apex.com', guessed=True))
        self.assertIsNotNone(site_icon.icon('uline', 'apex.com', sure=True))
        self.site(domain='uline.com', title='uline.com is for sale', **{'apple-touch-icon': picture()})
        self.assertIsNone(site_icon.icon('uline', 'uline.com', guessed=True))

    def test_robots(self):
        self.site(**{'apple-touch-icon': picture()})
        self.pages['https://walmart.com/robots.txt'] = 'User-agent: *\nDisallow: /'
        self.assertIsNone(site_icon.icon('walmart', 'walmart.com'))
        self.assertEqual(self.asked, ['https://walmart.com/robots.txt'])

    def test_only_public_addresses(self):
        for address in ('10.0.0.5', '127.0.0.1', '169.254.169.254', '::1', 'fd12::1'):
            self.hosts['inside.example'] = address
            for page in ('<link rel="apple-touch-icon" href="https://inside.example/x.png">',):
                self.site(page)
                self.assertIsNone(site_icon.icon('walmart', 'walmart.com'))
            self.pages['https://walmart.com/'] = ('http://inside.example/',)
            self.assertIsNone(site_icon.icon('walmart', 'walmart.com'))
        self.assertFalse([u for u in self.asked if 'inside' in u])
        with self.assertRaises(site_icon.Refused):
            site_icon.fetch('https://walmart.com:5432/', 100)
        with self.assertRaises(site_icon.Refused):
            site_icon.fetch('file:///etc/passwd', 100)


@override_settings(LOGO_DEV_KEY='pk_1', LOGO_DEV_SECRET_KEY='sk_secret')
class LogoTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)
        logos.cache.delete(logos.PAUSED)
        self.status, self.asked, self.data = 200, [], picture()
        self.url = 'https://img.logo.dev/assets/x?token=t'
        self.sites, self.icons, self.scraped = {}, {}, []

        def icon(core, site, sure=False, guessed=False):
            self.scraped.append((site, sure, guessed))
            return self.icons.get(site)
        for name, value in (('requests.get', self.answer), ('_from_wikidata', lambda names: {n: self.sites[n] for n in names if n in self.sites}),
                            ('site_icon.icon', icon), ('GAP', 0), ('AT_ONCE', 1)):
            patcher = patch(f'jobs.logos.{name}', value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def answer(self, url, params=None, headers=None, **kwargs):
        if url == logos.API:
            self.asked.append(params)
            self.assertEqual(headers, {'Authorization': 'Bearer sk_secret'})
            return Mock(status_code=self.status, json=lambda: {'data': {'url': self.url}})
        self.assertTrue(url.startswith('https://img.logo.dev/'))
        return Mock(status_code=200, content=self.data)

    def board(self, name, rank=2, url='https://boards.greenhouse.io/x/1'):
        board = Board.objects.create(source='greenhouse', slug=name, name=name, rank=rank, job_count=1)
        BoardJob.objects.create(board=board, job_id='1', title='T', url=url, digest='')

    def sources(self):
        return dict(Logo.objects.values_list('company', 'source'))

    def logo(self, company='Uline'):
        return self.client.get(reverse('company_logo', args=[company]))

    def test_the_run(self):
        JobApplication.objects.create(user=self.user, company='Tarro', job_title='T', applied_date=date.today())
        self.board('Uline')
        self.board('Tesla', url='https://www.tesla.com/careers/1')
        self.sites = {'Uline': 'uline.com'}
        self.icons = {'uline.com': b'u', 'tesla.com': b't'}
        logos.run()
        self.assertEqual(self.sources(), {'uline': 'website', 'tesla': 'website', 'tarro': 'logo.dev'})
        self.assertEqual(self.asked, [{'name': 'Tarro'}])  # only the missing one
        self.assertIn(('tesla.com', False, False), self.scraped)
        self.assertNotIn('greenhouse.io', [s for s, *_ in self.scraped])
        # The next run only does a company that is new.
        self.scraped, self.asked = [], []
        self.board('Micron')
        self.icons['micron.com'] = b'm'
        logos.run()
        self.assertEqual((self.scraped, self.asked), ([('micron.com', False, True)], []))
        self.assertEqual(self.logo('ULINE').content, b'u')

    def test_out_of_credits(self):
        self.status = 402
        for name in ('Uline', 'Micron'):
            self.board(name)
        logos.run()
        self.assertEqual((len(self.asked), self.sources()), (1, {'uline': '', 'micron': ''}))
        r = self.logo('Uline')
        self.assertTrue(r.url.startswith('https://img.logo.dev/name/uline?token=pk_1&'))
        self.assertNotIn('sk_secret', r.url)
        logos.cache.delete(logos.PAUSED)  # they renew
        self.status, self.scraped = 200, []
        logos.run()
        self.assertEqual((self.sources(), self.scraped), ({'uline': 'logo.dev', 'micron': 'logo.dev'}, []))

    def test_a_website_builders_icon_is_nobodys_logo(self):
        self.icons = {'acme.com': b'wix', 'globex.com': b'wix', 'initech.com': b'i'}
        self.sites = {'Acme': 'acme.com', 'Globex': 'globex.com', 'Initech': 'initech.com'}
        logos._keep(logos._scrape(['Acme']))
        logos._keep(logos._scrape(['Globex', 'Initech']))
        self.assertEqual(self.sources(), {'acme': '', 'globex': '', 'initech': 'website'})

    def test_wikidata_being_down_loses_nobody(self):
        self.board('Uline')
        with patch('jobs.logos._from_wikidata', side_effect=requests.ConnectionError):
            logos.run()
        self.assertFalse(Logo.objects.exists())

    def test_one_run_at_a_time(self):
        self.assertTrue(logos._claim())
        self.assertFalse(logos._claim())
        FileRead.objects.update(read_at=datetime.now(timezone.utc) - timedelta(minutes=10))  # stopped by a new version
        self.assertTrue(logos._claim())
        with override_settings(STORE_LOGOS=True), patch('jobs.logos.subprocess.Popen') as start:
            logos.run_in_background()
            start.assert_not_called()
            FileRead.objects.update(read_at=datetime.now(timezone.utc) - timedelta(minutes=10))
            logos.run_in_background()
            start.assert_called_once()

    def test_wrong_logo_is_replaced(self):
        from django.core.management import call_command
        Logo.objects.create(company='walmart', image=b'bad', kind='image/webp', source='website', checked_at=datetime.now(timezone.utc))
        call_command('store_logos', wrong=['Walmart'], stdout=Mock())
        self.assertEqual(self.sources(), {'walmart': 'logo.dev'})

    def test_company_nobody_has_a_logo_for(self):
        self.status = 404
        logos._one('Uline')
        logos._one('Uline')
        self.assertEqual((self.logo().status_code, Logo.objects.get().asked), (404, True))

    def test_names_that_need_care(self):
        logos._one('Chess.com')
        self.assertEqual((self.scraped[0], self.asked[0]), (('chess.com', True, False), {'domain': 'Chess.com'}))
        self.assertIn('/name/r%2Fga?', logos.link('R/GA'))
        self.assertEqual(logos._main('careers.walmart.com'), 'walmart.com')
        self.assertEqual(logos._main('jobs.tesco.co.uk'), 'tesco.co.uk')
        self.assertTrue(logos._someone_elses('careers.google.com', 'Uline'))
        self.assertFalse(logos._someone_elses('careers.google.com', 'Google LLC'))

    def test_only_keeps_pictures_from_logo_dev(self):
        self.data = b'<html>'
        self.assertIsNone(logos._try('Uline'))
        self.data, self.url = picture(), 'https://evil.example/x'
        self.assertIsNone(logos._try('Uline'))
        self.assertFalse(Logo.objects.exists())

    def test_browsers_ask_again_after_a_change(self):
        JobApplication.objects.create(user=self.user, company='R/GA', job_title='T', applied_date=date.today())
        self.assertContains(self.client.get(reverse('application_list')), '/logo/R/GA/?v=3')
        self.assertContains(self.client.get(reverse('find_jobs')), "/?v=3'")

    def test_the_page_does_not_wait(self):
        import threading
        import time
        go, done = threading.Event(), []

        def slow(company):
            go.wait(5)
            done.append(company)
        with override_settings(STORE_LOGOS=True), patch('jobs.logos._one', slow):
            for company in ('Uline', 'Tesla', 'Walmart', 'uline'):
                self.assertEqual(self.logo(company).status_code, 302)
            self.assertEqual(done, [])
            go.set()
            for _ in range(100):
                if len(done) == 3 and not logos._waiting:
                    break
                time.sleep(.05)
        self.assertEqual(done, ['Uline', 'Tesla', 'Walmart'])

    def test_without_keys(self):
        with override_settings(LOGO_DEV_KEY='', LOGO_DEV_SECRET_KEY=''):
            self.assertEqual(self.logo().status_code, 404)
            self.client.logout()
            self.assertNotContains(self.client.get(reverse('landing')), 'Logo.dev')
        self.assertEqual(self.asked, [])
        self.assertContains(self.client.get(reverse('landing')), 'Logos provided by Logo.dev')


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class SavedTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)

    def save(self, on='1', link='https://x.com/1?utm_source=a', **more):
        return self.client.post(reverse('save_job'), {'on': on, 'id': 'ashby-1', 'job_link': link, 'job_title': 'Data Engineer', 'company': 'Tesla', 'employment_type': 'full_time', **more})

    def page(self, **params):
        return self.client.get(reverse('saved_jobs'), params)

    def test_save_fill_in_and_let_go(self):
        self.assertContains(self.page(), 'Nothing saved yet')
        self.assertEqual(self.save().json(), {'saved': True})
        self.save(description='Build pipelines')
        job = SavedJob.objects.get()
        self.assertEqual((job.job_link, job.description, job.type_label), ('https://x.com/1', 'Build pipelines', 'Full-time'))
        self.assertContains(self.page(job=job.pk), 'Build pipelines')
        self.assertEqual(self.client.get(reverse('find_jobs')).context['saved_jobs'], ['https://x.com/1'])
        self.assertEqual(self.save(on='0').json(), {'saved': False})
        self.assertFalse(SavedJob.objects.exists())
        self.assertEqual(self.save(job_title='').status_code, 400)
        self.assertEqual(self.save(link='', id='').status_code, 400)

    def test_applying_moves_it(self):
        Resume.objects.create(user=self.user, filename='cv.pdf', text='SQL', file=SimpleUploadedFile('cv.pdf', b'cv'))
        self.save()
        r = self.client.post(reverse('saved_jobs'), {'action': 'applied', 'job': SavedJob.objects.get().pk})
        app = JobApplication.objects.get()
        self.assertRedirects(r, reverse('application_detail', args=[app.pk]))
        self.assertEqual((app.company, app.status, app.resume.read(), SavedJob.objects.count()), ('Tesla', 'applied', b'cv', 0))

    def test_lets_go_once_applied_elsewhere(self):
        self.save()
        self.save(link='https://x.com/2', job_title='Data Analyst')
        self.save(link='https://x.com/3', job_title='Kept')
        JobApplication.objects.create(user=self.user, job_title='Kept', company='Tesla', applied_date=date.today() - timedelta(days=9))  # an older one
        JobApplication.objects.create(user=self.user, job_title='Other', company='Tesla', job_link='https://x.com/1')
        JobApplication.objects.create(user=self.user, job_title='data analyst', company='TESLA', from_email=True)
        self.assertEqual([j.job_title for j in self.page().context['jobs']], ['Kept'])
        self.client.post(reverse('find_jobs_track'), {'choice': 'none', 'id': 'ashby-1', 'job_link': 'https://x.com/3', 'job_title': 'Kept', 'company': 'Tesla'})
        self.assertFalse(SavedJob.objects.exists())

    def test_private(self):
        self.save()
        job = SavedJob.objects.get()
        self.client.force_login(User.objects.create_user('b', 'b@example.com', 'pw'))
        self.assertNotContains(self.page(job=job.pk), 'Data Engineer')
        for action in ('applied', 'remove'):
            self.assertEqual(self.client.post(reverse('saved_jobs'), {'action': action, 'job': job.pk}).status_code, 404)


class ProfileTests(TestCase):
    AI = {'headline': 'Data Analyst', 'location': 'Denver, CO', 'about': 'I build reports. [email]',
          'work': [{'title': 'Analyst', 'place': 'Old Co', 'start': '2019', 'end': '2021'}, {'title': 'Lead', 'place': 'New Co', 'start': '2021', 'end': 'Now'}, {'place': 'no title'}, 'junk'],
          'education': [{'title': 'BS', 'place': 'State', 'start': 2015, 'end': None}], 'project': 'none'}

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)

    def post(self, **data):
        return self.client.post(reverse('profile'), data, follow=True)

    def fill(self):
        reply = Mock(status_code=200, json=lambda: {'choices': [{'message': {'content': json.dumps(self.AI)}}]})
        with patch.dict('os.environ', {'GROQ_API_KEY': 'k'}), patch('jobs.ats_check.requests.post', return_value=reply) as post:
            return self.post(action='fill'), post

    def test_add_edit_remove(self):
        self.assertContains(self.client.get(reverse('profile')), 'Add your resume to start')
        r = self.post(action='item', section='work', title='Analyst', place='Acme', start='2023', end='Now', link='acme.com')
        self.assertContains(r, 'Analyst at Acme')
        item = ProfileItem.objects.get()
        self.assertEqual(item.link, 'https://acme.com')
        self.post(action='item', entry=item.pk, section='work', title='Senior Analyst', place='Acme')
        self.assertEqual(ProfileItem.objects.get().title, 'Senior Analyst')
        self.assertContains(self.post(action='item', section='work', title='X', link='javascript:alert(1)'), 'Not saved')
        self.post(action='remove', entry=item.pk)
        self.assertFalse(ProfileItem.objects.exists())

    def test_contact_links(self):
        for place, href in (('me@x.com', 'mailto:me@x.com'), ('linkedin.com/in/me', 'https://linkedin.com/in/me'), ('HTTP://x.com', 'https://x.com'), ('username', ''), ('javascript:alert(1)', '')):
            self.assertEqual(ProfileItem(section='contact', title='T', place=place).href, href, place)

    def test_about_and_photo(self):
        from PIL import Image
        out = io.BytesIO()
        Image.new('RGB', (900, 500), 'red').save(out, 'JPEG')
        r = self.post(action='about', first_name='Sara', last_name='L', headline='Analyst', location='Denver', website='sara.com/', photo=SimpleUploadedFile('p.jpg', out.getvalue()))
        self.assertContains(r, 'Analyst in Denver')
        self.assertContains(r, '>sara.com</a>')
        photo = self.client.get(reverse('profile_photo'))
        self.assertEqual(Image.open(io.BytesIO(photo.content)).size, (256, 256))
        self.assertContains(self.post(action='about', first_name='Sara', photo=SimpleUploadedFile('p.jpg', b'no')), 'could not be read')
        self.post(action='about', first_name='Sara', no_photo='1')
        self.assertEqual(self.client.get(reverse('profile_photo')).status_code, 404)

    def test_fill_from_resume(self):
        self.assertContains(self.fill()[0], 'Add a resume first')
        Resume.objects.create(user=self.user, filename='cv.pdf', text=RESUME + 'jane@doe.com')
        self.post(action='about', first_name='Sara', headline='Mine')
        r, post = self.fill()
        self.assertNotIn('jane@doe.com', str(post.call_args.kwargs['json']))
        mine = Profile.objects.get()
        self.assertEqual((mine.headline, mine.location, mine.about), ('Mine', 'Denver, CO', 'I build reports.'))
        self.assertEqual([i.title for i in dict((s, items) for s, _, items in r.context['sections'])['work']], ['Lead', 'Analyst'])
        self.assertEqual(ProfileItem.objects.get(section='education').start, '2015')
        self.fill()
        self.assertEqual(ProfileItem.objects.count(), 3)

    def test_private(self):
        item = ProfileItem.objects.create(user=self.user, section='work', title='Secret')
        self.client.force_login(User.objects.create_user('b', 'b@example.com', 'pw'))
        self.assertNotContains(self.client.get(reverse('profile')), 'Secret')
        self.assertEqual(self.post(action='remove', entry=item.pk).status_code, 404)
