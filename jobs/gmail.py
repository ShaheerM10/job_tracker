"""Connect Gmail with one click, read-only, and hand the emails that look like job applications to mail.py.

Uses the same Google project as signing in. The key Google gives is encrypted before it is saved.
"""
import base64
import hashlib
import html
import logging
import secrets
import subprocess
import sys
import time
from datetime import datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from . import mail
from .models import MailConnection, MailEvent

log = logging.getLogger(__name__)
SCOPE = 'https://www.googleapis.com/auth/gmail.readonly'
API = 'https://gmail.googleapis.com/gmail/v1/users/me/'
TOKEN = 'https://oauth2.googleapis.com/token'
EVERY = timedelta(minutes=15)
LONGEST = timedelta(minutes=15)  # one reading; the rest is left for the next
GAP = .25  # seconds between emails, as Gmail limits how many can be opened a minute
BACK = 200  # days of older rejections to read, once

NOT = ' -in:sent -in:drafts -in:chats -subject:"job alert"'
REPLIES = ('("moving forward" OR "move forward" OR "not selected" OR "other candidates" OR "not to proceed" OR "not be proceeding" OR '
           '"no longer under consideration" OR "has been filled" OR (unfortunately application))')
APPLIED = '("for applying" OR "your application" OR "you applied" OR "applied to" OR "application received" OR "application submitted" OR "indeed application")'


class Problem(Exception):
    """Something to tell the user. `lost` means they have to connect again."""

    def __init__(self, text, lost=False):
        super().__init__(text)
        self.lost = lost


def ready():
    return bool(settings.GMAIL_CLIENT_ID and settings.GMAIL_CLIENT_SECRET)


# ── Connecting ───────────────────────────────────────────────
def _box():
    secret = f'{settings.SECRET_KEY}|{settings.GMAIL_CLIENT_SECRET}'
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))


def ask(session, back_to, email=''):
    """The Google page to send someone to."""
    state, check = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    session['gmail_ask'] = [state, check]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(check.encode()).digest()).decode().rstrip('=')
    return 'https://accounts.google.com/o/oauth2/v2/auth?' + urlencode({
        'client_id': settings.GMAIL_CLIENT_ID, 'redirect_uri': back_to, 'response_type': 'code', 'scope': SCOPE, 'access_type': 'offline',
        'prompt': 'consent', 'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256', **({'login_hint': email} if email else {})})


def answer(session, params, back_to, user, zone):
    """Finish connecting, with what Google sent back."""
    state, check = session.pop('gmail_ask', None) or ('', '')
    if not state or not secrets.compare_digest(state, params.get('state', '')):
        raise Problem('That took too long or was started in another window. Try again.')
    if not params.get('code'):
        raise Problem('Gmail was not connected, as permission was not given.')
    found = _token(grant_type='authorization_code', code=params['code'], redirect_uri=back_to, code_verifier=check)
    if SCOPE not in found.get('scope', '').split() or not found.get('refresh_token'):
        raise Problem('Trackr needs permission to read your email for this. Try again and tick that box.')
    address = _get('profile', found['access_token']).get('emailAddress', '')
    return MailConnection.objects.update_or_create(user=user, defaults={
        'address': address[:254], 'key': _box().encrypt(found['refresh_token'].encode()).decode(), 'zone': zone, 'checked_at': None, 'busy_until': None,
        'older': '', 'problem': '', 'lost': False})[0]


def disconnect(connection):
    try:
        requests.post('https://oauth2.googleapis.com/revoke', data={'token': _box().decrypt(connection.key.encode()).decode()}, timeout=10)
    except (requests.RequestException, InvalidToken):
        pass  # it can also be removed at myaccount.google.com
    connection.delete()


# ── Talking to Google ────────────────────────────────────────
def _token(**data):
    try:
        r = requests.post(TOKEN, data={'client_id': settings.GMAIL_CLIENT_ID, 'client_secret': settings.GMAIL_CLIENT_SECRET, **data}, timeout=20)
        found = r.json()
    except (requests.RequestException, ValueError):
        raise Problem("Google couldn't be reached. Trackr will try again.")
    if r.status_code == 200 and found.get('access_token'):
        return found
    if found.get('error') == 'invalid_grant':
        raise Problem('Google no longer lets Trackr read this email. Connect it again.', lost=True)
    log.warning('Google refused a token: %s', found.get('error'))
    raise Problem('Google refused the connection. Check the client ID and secret.')


def _get(path, access, **params):
    slow = False
    for wait in (2, 10, 30, 60, None):
        try:
            r = requests.get(API + path, params=params, headers={'Authorization': f'Bearer {access}'}, timeout=30)
        except requests.RequestException:
            r = None
        if r is not None and r.status_code == 200:
            return r.json()
        if r is not None and r.status_code == 404:
            return {}
        if r is not None and r.status_code == 403 and ('accessNotConfigured' in r.text or 'SERVICE_DISABLED' in r.text):
            raise Problem('The Gmail API is turned off. Turn it on in Google Cloud, then connect again.')
        if r is not None and r.status_code == 401:
            raise Problem('Google no longer lets Trackr read this email. Connect it again.', lost=True)
        slow = r is not None and (r.status_code == 429 or r.status_code == 403 and 'limit' in r.text.lower())
        if wait:
            time.sleep(wait)
    raise Problem('Gmail asked Trackr to slow down. It carries on by itself.' if slow else "Gmail couldn't be read just now. Trackr will try again.")


def _text(part, kind):
    if part.get('mimeType') == kind and (part.get('body') or {}).get('data'):
        data = part['body']['data']
        return base64.urlsafe_b64decode(data + '=' * (-len(data) % 4)).decode('utf-8', 'replace')
    return next(filter(None, (_text(p, kind) for p in part.get('parts') or [])), '')


def _message(number, access, zone, old):
    time.sleep(GAP)
    found = _get(f'messages/{number}', access, format='full')
    if not found:  # deleted since
        return None
    part = found.get('payload') or {}
    heads = {h['name'].lower(): h['value'] for h in part.get('headers') or []}
    return {'id': number, 'old': old, 'from': heads.get('from', ''), 'subject': heads.get('subject', ''),
            'day': datetime.fromtimestamp(int(found['internalDate']) / 1000, zone).date().isoformat(),
            'text': _text(part, 'text/plain') or _text(part, 'text/html') or html.unescape(found.get('snippet', ''))}


# ── Reading ──────────────────────────────────────────────────
def _take(user, numbers, access, zone, old=False):
    known = set(MailEvent.objects.filter(user=user, message_id__in=numbers).values_list('message_id', flat=True))
    found = [m for m in (_message(n, access, zone, old) for n in numbers if n not in known) if m]
    for m in sorted(found, key=lambda m: m['day']):
        mail.receive(user, m)


def read(connection):
    """Read what is new since last time, then older rejections if that hasn't been finished."""
    began, now = time.monotonic(), timezone.now()
    try:
        mail.settle(connection.user)
        zone = ZoneInfo(connection.zone or 'UTC')
        access = _token(grant_type='refresh_token', refresh_token=_box().decrypt(connection.key.encode()).decode())['access_token']
        since = connection.checked_at - timedelta(hours=1) if connection.checked_at else now - timedelta(days=3)
        page, numbers = '', []
        while True:
            found = _get('messages', access, q=f'({APPLIED} OR {REPLIES}) after:{int(since.timestamp())}{NOT}', maxResults=100, **({'pageToken': page} if page else {}))
            numbers += [m['id'] for m in found.get('messages') or []]
            page = found.get('nextPageToken')
            if not page:
                break
        for i in range(0, len(numbers), 25):
            _take(connection.user, numbers[i:i + 25], access, zone)
        connection.checked_at, connection.problem = now, ''
        connection.save(update_fields=['checked_at', 'problem'])
        while connection.older != 'done' and time.monotonic() - began < LONGEST.total_seconds() * .5:
            found = _get('messages', access, q=f'{REPLIES} older_than:3d newer_than:{BACK}d{NOT}', maxResults=25,
                         **({'pageToken': connection.older} if connection.older else {}))
            _take(connection.user, [m['id'] for m in found.get('messages') or []], access, zone, old=True)
            connection.older = found.get('nextPageToken') or 'done'
            connection.save(update_fields=['older'])
    except InvalidToken:
        connection.problem, connection.lost = 'The saved connection can no longer be opened. Connect it again.', True
    except Problem as e:
        connection.problem, connection.lost = str(e), e.lost
    finally:
        connection.busy_until = None
        connection.save(update_fields=['problem', 'lost', 'busy_until'])


def _due(connections):
    now = timezone.now()
    return connections.filter(Q(busy_until=None) | Q(busy_until__lt=now), lost=False).filter(
        Q(checked_at=None) | Q(checked_at__lt=now - EVERY) | ~Q(older='done'))


def read_due():
    """Read every connected email that is due. Runs as its own process, manage.py read_mail."""
    for connection in _due(MailConnection.objects.select_related('user')):
        # Whoever sets this first reads it, so two processes never read the same one.
        if _due(MailConnection.objects.filter(pk=connection.pk)).update(busy_until=timezone.now() + LONGEST):
            try:
                read(connection)
            except Exception:
                log.exception('Could not read the email of user %s', connection.user_id)


def read_in_background(user):
    """Start reading if this user's email is due. Emails wait in Gmail, so nothing is missed between visits."""
    if settings.READ_MAIL and _due(MailConnection.objects.filter(user=user)).exists():
        subprocess.Popen([sys.executable, str(settings.BASE_DIR / 'manage.py'), 'read_mail'], cwd=settings.BASE_DIR,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
