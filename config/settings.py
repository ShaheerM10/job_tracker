from pathlib import Path
import os
import sys
from dotenv import load_dotenv
import dj_database_url

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get('SECRET_KEY', 'django-insecure-change-in-production')
DEBUG = os.environ.get('DEBUG', 'True') == 'True'
ALLOWED_HOSTS = ['*', 'jobtracker-production-b988.up.railway.app']

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.sites',
    'allauth',
    'allauth.account',
    'allauth.socialaccount',
    'allauth.socialaccount.providers.google',
    'jobs',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'allauth.account.middleware.AccountMiddleware',
    'jobs.middleware.TimezoneMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'


# Job search (Find Jobs page): set one of these
# Company logos, from logo.dev. The first (pk_…) shows them, and the second (sk_…) keeps copies in the database.
LOGO_DEV_KEY = os.environ.get('LOGO_DEV_KEY', '')
LOGO_DEV_SECRET_KEY = os.environ.get('LOGO_DEV_SECRET_KEY', '')
JSEARCH_API_KEY = os.environ.get('JSEARCH_API_KEY', '')  # from app.openwebninja.com
RAPIDAPI_KEY = os.environ.get('RAPIDAPI_KEY', '')
# Trackr's own job collection. JOB_COMPANIES=5000 keeps only the first 5,000 companies in jobs/boards.txt.
# Left out, it is every company on SQLite and 300 on a hosted database.
COLLECT_JOBS = os.environ.get('COLLECT_JOBS', 'True') == 'True' and 'test' not in sys.argv
JOB_COMPANIES = int(os.environ.get('JOB_COMPANIES') or 0)

# Workday turns away hosted servers, so a hosted site leaves it out unless COLLECT_WORKDAY=True. Instead,
# `manage.py collect_jobs --live` on a home computer saves Workday jobs into the site's database (LIVE_DATABASE_URL in .env).
COLLECT_WORKDAY = os.environ.get('COLLECT_WORKDAY', '') == 'True'

# Jobs Trackr didn't collect itself are added from Stapply's free daily file (jobs/stapply.py). Left out, a hosted site does this.
JOB_FILE = 'False' if 'test' in sys.argv else os.environ.get('JOB_FILE', '')
JOB_FILE_DAYS = int(os.environ.get('JOB_FILE_DAYS') or 30)  # how old a job can be
JOB_FILE_TEXT = os.environ.get('JOB_FILE_TEXT', 'True') == 'True'  # keep descriptions, which belong to the employers
JOB_FILE_LIMIT = int(os.environ.get('JOB_FILE_LIMIT') or 500_000)  # jobs from the file, so the database can't fill up
COLLECT_LIVE = 'collect_jobs' in sys.argv and '--live' in sys.argv
if COLLECT_LIVE and not os.environ.get('LIVE_DATABASE_URL', '').startswith('postgres'):
    sys.exit('Add LIVE_DATABASE_URL to .env first. In Railway it is DATABASE_PUBLIC_URL, under Postgres > Variables.')

DATABASES = {
    'default': dj_database_url.parse(os.environ['LIVE_DATABASE_URL']) if COLLECT_LIVE else dj_database_url.config(
        default=os.environ.get('DATABASE_URL'),
        conn_max_age=600
    )
}

if DATABASES['default']['ENGINE'].endswith('sqlite3'):
    # Lets people search while jobs are being collected.
    DATABASES['default']['OPTIONS'] = {
        'timeout': 30, 'transaction_mode': 'IMMEDIATE',
        'init_command': 'PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA cache_size=-64000;',
    }

# Finds every company's logo in the background (jobs/logos.py). Left out, a hosted site does this.
STORE_LOGOS = 'test' not in sys.argv and not COLLECT_LIVE and (
    os.environ.get('STORE_LOGOS', '') == 'True' or 'STORE_LOGOS' not in os.environ and not DATABASES['default']['ENGINE'].endswith('sqlite3'))

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static'] if (BASE_DIR / 'static').exists() else []
STATIC_ROOT = BASE_DIR / 'staticfiles'
# Serve static files straight from the app, so a deploy doesn't depend on collectstatic having run.
WHITENOISE_USE_FINDERS = True

MEDIA_URL = '/media/'
MEDIA_ROOT = os.environ.get('MEDIA_ROOT', str(BASE_DIR / 'media'))

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

SITE_ID = 1

AUTHENTICATION_BACKENDS = [
    'django.contrib.auth.backends.ModelBackend',
    'allauth.account.auth_backends.AuthenticationBackend',
]

# Email tracking (jobs/gmail.py). Uses the project people sign in with, unless it is given its own.
GMAIL_CLIENT_ID = os.environ.get('GMAIL_CLIENT_ID') or os.environ.get('GOOGLE_CLIENT_ID', '')
GMAIL_CLIENT_SECRET = os.environ.get('GMAIL_CLIENT_SECRET') or os.environ.get('GOOGLE_CLIENT_SECRET', '')
READ_MAIL = 'test' not in sys.argv

SOCIALACCOUNT_PROVIDERS = {
    'google': {
        'SCOPE': ['profile', 'email'],
        'AUTH_PARAMS': {'access_type': 'online'},
        'APP': {
            'client_id': os.environ.get('GOOGLE_CLIENT_ID', ''),
            'secret': os.environ.get('GOOGLE_CLIENT_SECRET', ''),
            'key': '',
        }
    }
}

LOGIN_REDIRECT_URL = '/applications/'
LOGOUT_REDIRECT_URL = '/'
SOCIALACCOUNT_AUTO_SIGNUP = True
ACCOUNT_EMAIL_VERIFICATION = 'none'
ACCOUNT_LOGIN_METHODS = {'email'}
ACCOUNT_SIGNUP_FIELDS = ['email*', 'password1*', 'password2*']

# Skip intermediate 'Sign in via Google' confirmation page
SOCIALACCOUNT_LOGIN_ON_GET = True

# Fix HTTPS on Railway
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')