import zlib
from zoneinfo import ZoneInfo

import datetime
import re
import secrets
from django.db import models, transaction
from django.contrib.auth.models import User


class JobApplication(models.Model):
    STATUS_CHOICES = [
        ('applied', 'Applied'),
        ('screening', 'Screening'),
        ('interview', 'Interview'),
        ('technical', 'Technical Round'),
        ('offer', 'Offer Received'),
        ('rejected', 'Rejected'),
        ('withdrawn', 'Withdrawn'),
        ('accepted', 'Accepted'),
    ]

    EMPLOYMENT_TYPE_CHOICES = [
        ('', '—'),
        ('full_time', 'Full-time'),
        ('part_time', 'Part-time'),
        ('contract', 'Contract'),
        ('internship', 'Internship'),
        ('temporary', 'Temporary'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='applications')
    job_title = models.CharField(max_length=200)
    company = models.CharField(max_length=200)
    location = models.CharField(max_length=200, blank=True, null=True)
    salary_range = models.CharField(max_length=120, blank=True, null=True)
    employment_type = models.CharField(max_length=20, choices=EMPLOYMENT_TYPE_CHOICES, blank=True, default='')
    job_link = models.URLField(max_length=1000, blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    resume = models.FileField(upload_to='resumes/', blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='applied')
    applied_date = models.DateField(default=datetime.date.today)
    updated_at = models.DateTimeField(auto_now=True)
    notes = models.TextField(blank=True, null=True)
    from_email = models.BooleanField(default=False)  # added by jobs/mail.py
    title_missing = models.BooleanField(default=False)  # the email didn't say which job

    class Meta:
        ordering = ['-applied_date']

    def __str__(self):
        return f"{self.job_title} at {self.company}"

    @property
    def status_color(self):
        colors = {
            'applied': 'blue',
            'screening': 'purple',
            'interview': 'yellow',
            'technical': 'orange',
            'offer': 'green',
            'rejected': 'red',
            'withdrawn': 'gray',
            'accepted': 'emerald',
        }
        return colors.get(self.status, 'gray')


class Resume(models.Model):
    """A resume the user keeps. The main one gives match scores and is attached to new applications."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='resumes')
    is_main = models.BooleanField(default=False)
    filename = models.CharField(max_length=200)
    file = models.FileField(upload_to='current_resumes/', blank=True)
    text = models.TextField()
    years = models.FloatField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-is_main', '-created_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['user'], condition=models.Q(is_main=True), name='one_main_resume')]

    def __str__(self):
        return f"{self.filename} ({self.user.email})"

    def save(self, *args, **kwargs):
        """The first resume is the main one."""
        if not self.is_main and not Resume.objects.filter(user=self.user, is_main=True).exclude(pk=self.pk).exists():
            self.is_main = True
        super().save(*args, **kwargs)

    @classmethod
    def main(cls, user):
        return cls.objects.filter(user=user, is_main=True).first()

    @property
    def kind(self):
        return self.filename.rsplit('.', 1)[-1].upper()[:4]

    def make_main(self):
        with transaction.atomic():
            Resume.objects.filter(user=self.user, is_main=True).exclude(pk=self.pk).update(is_main=False)
            Resume.objects.filter(pk=self.pk).update(is_main=True)
        self.is_main = True


class SavedJob(models.Model):
    """A job kept to apply to later. See jobs/saved.py."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='saved_jobs')
    key = models.CharField(max_length=64)
    job_id = models.CharField(max_length=200, blank=True)
    job_title = models.CharField(max_length=200)
    company = models.CharField(max_length=200)
    location = models.CharField(max_length=200, blank=True)
    salary_range = models.CharField(max_length=120, blank=True)
    employment_type = models.CharField(max_length=20, blank=True)
    experience = models.CharField(max_length=60, blank=True)
    job_link = models.CharField(max_length=1000, blank=True)
    description = models.TextField(blank=True)
    saved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-saved_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['user', 'key'], name='one_saved_job_per_link')]

    def __str__(self):
        return f"{self.job_title} at {self.company}"

    @property
    def type_label(self):
        return dict(JobApplication.EMPLOYMENT_TYPE_CHOICES).get(self.employment_type, '') if self.employment_type else ''


class Profile(models.Model):
    """What the user says about themselves. See jobs/profile.py."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    headline = models.CharField(max_length=120, blank=True)
    location = models.CharField(max_length=120, blank=True)
    website = models.CharField(max_length=300, blank=True)
    about = models.TextField(max_length=2000, blank=True)
    photo = models.BinaryField(default=bytes, blank=True)

    def __str__(self):
        return self.user.email

    @property
    def site_name(self):
        return re.sub(r'^https?://(?:www\.)?|/+$', '', self.website)


class ProfileItem(models.Model):
    """One job, degree, project or link on a profile."""
    SECTIONS = [(s, s) for s in ('work', 'project', 'education', 'certificate', 'writing', 'speaking', 'contact')]
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='profile_items')
    section = models.CharField(max_length=12, choices=SECTIONS)
    title = models.CharField(max_length=200)
    place = models.CharField(max_length=200, blank=True)
    location = models.CharField(max_length=120, blank=True)
    start = models.CharField(max_length=20, blank=True)
    end = models.CharField(max_length=20, blank=True)
    details = models.TextField(max_length=1000, blank=True)
    link = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ['pk']

    def __str__(self):
        return f"{self.title} ({self.user.email})"

    @property
    def when(self):
        """For sorting: what continues first, then by year."""
        def year(text):
            found = re.search(r'(?:19|20)\d\d', text)
            return int(found[0]) if found else 9999 if re.search(r'now|present|current|today', text, re.I) else 0
        return year(self.end) or year(self.start), year(self.start), -(self.pk or 0)

    @property
    def href(self):
        """Where a contact entry leads: its link, or what was typed if that is an address."""
        if self.link or self.section != 'contact':
            return self.link
        if re.fullmatch(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+', self.place):
            return 'mailto:' + self.place
        plain = re.sub(r'^https?://', '', self.place, flags=re.I)
        return 'https://' + plain if re.fullmatch(r'[\w-]+(?:\.[\w-]+)+(?:/\S*)?', plain) else ''


class TailoredResume(models.Model):
    """A resume written for one job. Used instead of the current resume to score and track that job."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='tailored_resumes')
    job_key = models.CharField(max_length=64)
    filename = models.CharField(max_length=200)
    file = models.FileField(upload_to='tailored_resumes/')
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'job_key'], name='one_tailored_resume_per_job')]

    def __str__(self):
        return f"{self.filename} ({self.user.email})"


class Board(models.Model):
    """A company whose public job page Trackr reads."""
    source = models.CharField(max_length=20)
    slug = models.CharField(max_length=200)  # for Workday, tenant/server/site
    name = models.CharField(max_length=200)
    listed_name = models.CharField(max_length=200, blank=True)  # as in boards.txt, where some are unknown
    place = models.PositiveIntegerField(default=0)  # order in boards.txt
    rank = models.PositiveSmallIntegerField(default=3)  # 0 top, 1 well known, 2 large, 3 everyone else, 4 agency
    checked_at = models.DateTimeField(blank=True, null=True)
    next_check = models.DateTimeField(blank=True, null=True, db_index=True)
    full_check = models.DateTimeField(blank=True, null=True)  # when every page was last read (Workday)
    job_count = models.PositiveIntegerField(default=0)
    failures = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['source', 'slug'], name='one_board_per_page')]

    def __str__(self):
        return f"{self.name} ({self.source})"


class BoardJob(models.Model):
    """An open job collected from a company's own page. Shared by all users.

    There can be over a million, so rows stay small and the long text is in BoardJobText.
    """
    board = models.ForeignKey(Board, on_delete=models.CASCADE, related_name='jobs')
    job_id = models.CharField(max_length=200)
    title = models.CharField(max_length=200)
    url = models.TextField()
    location = models.CharField(max_length=300, blank=True)
    countries = models.CharField(max_length=100, blank=True)  # ',us,ca,'
    setting = models.CharField(max_length=10, blank=True)
    employment_type = models.CharField(max_length=20, blank=True)
    pay = models.CharField(max_length=120, blank=True)
    posted = models.DateField(blank=True, null=True)
    years = models.PositiveSmallIntegerField(blank=True, null=True)  # experience asked for, if known
    degree = models.PositiveSmallIntegerField(blank=True, null=True)
    senior = models.BooleanField(default=False)
    digest = models.CharField(max_length=16)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['board', 'job_id'], name='one_row_per_board_job')]

    def __str__(self):
        return f"{self.title} at {self.board.name}"


class BoardJobText(models.Model):
    """A collected job's description. Missing until fetched for systems that list jobs without one."""
    job = models.OneToOneField(BoardJob, on_delete=models.CASCADE, primary_key=True, related_name='text')
    packed = models.BinaryField()  # compressed, as this is most of the database. Empty for jobs from Stapply's file
    needs = models.JSONField(default=dict)
    skills = models.TextField(blank=True)

    @property
    def description(self):
        return zlib.decompress(self.packed).decode() if self.packed else ''


class FileRead(models.Model):
    """Which edition of each part of Stapply's daily file was last read. The one named '' is the file as a whole."""
    part = models.CharField(max_length=50, unique=True, blank=True)
    edition = models.CharField(max_length=100, blank=True)
    read_at = models.DateTimeField()

    def __str__(self):
        return self.part or 'All parts'


class MailConnection(models.Model):
    """Someone's Gmail, which Trackr may read. See jobs/gmail.py."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='mail_connection')
    address = models.CharField(max_length=254, blank=True)
    key = models.TextField()  # Google's refresh token, encrypted
    zone = models.CharField(max_length=60, blank=True)
    checked_at = models.DateTimeField(blank=True, null=True)
    busy_until = models.DateTimeField(blank=True, null=True)  # being read now
    problem = models.CharField(max_length=200, blank=True)
    lost = models.BooleanField(default=False)  # has to be connected again
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def first_day(self):
        """The day permission was given. Emails from before it are left alone."""
        return self.created_at.astimezone(ZoneInfo(self.zone or 'UTC')).date()

    def __str__(self):
        return self.user.email


class MailEvent(models.Model):
    """What Trackr understood from one email, and what it did about it. The email itself isn't kept."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='mail_events')
    message_id = models.CharField(max_length=200)
    kind = models.CharField(max_length=10)  # applied, rejected
    company = models.CharField(max_length=200)
    title = models.CharField(max_length=200, blank=True)
    day = models.DateField()
    application = models.ForeignKey(JobApplication, on_delete=models.SET_NULL, blank=True, null=True, related_name='mail_events')
    result = models.CharField(max_length=10)  # added, confirmed, rejected, choose, unmatched, undone
    previous_status = models.CharField(max_length=20, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-day', '-pk']
        constraints = [models.UniqueConstraint(fields=['user', 'message_id'], name='one_event_per_email')]

    def __str__(self):
        return f"{self.kind} at {self.company}"


class ApplyClick(models.Model):
    """A job someone went to apply for from Find jobs, which tells which one a confirmation email is about."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='apply_clicks')
    job_title = models.CharField(max_length=200)
    company = models.CharField(max_length=200)
    location = models.CharField(max_length=200, blank=True)
    salary_range = models.CharField(max_length=120, blank=True)
    employment_type = models.CharField(max_length=20, blank=True)
    job_link = models.CharField(max_length=1000, blank=True)
    clicked_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.job_title} at {self.company}"


class Logo(models.Model):
    """A company's logo, looked for once. See jobs/logos.py. The image is empty if none was found."""
    company = models.CharField(max_length=200, unique=True)  # in lower case
    image = models.BinaryField()
    kind = models.CharField(max_length=40, blank=True)
    source = models.CharField(max_length=10, blank=True)  # website, logo.dev
    site = models.CharField(max_length=253, blank=True)
    mark = models.CharField(max_length=64, blank=True, db_index=True)  # the picture's fingerprint
    asked = models.BooleanField(default=False)  # whether Logo.dev has answered
    checked_at = models.DateTimeField()

    def __str__(self):
        return self.company


class AuthToken(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='auth_tokens')
    token = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def create_for_user(cls, user):
        tok = secrets.token_urlsafe(48)
        return cls.objects.create(user=user, token=tok)

    def __str__(self):
        return f"Token for {self.user.email}"
