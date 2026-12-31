"""Company logos from Logo.dev, asked for once and then kept in the database.

Keeping a copy costs credits, and the free plan has enough for about 250 companies a month. Companies that aren't stored
yet are shown with Logo.dev's image links, which are free, and are stored as they are seen and credits allow.
"""
import logging
import re
import threading
from datetime import timedelta
from urllib.parse import quote, urlsplit

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .models import Logo

log = logging.getLogger(__name__)
API = 'https://api.logo.dev/v2/brands/logo'
IMAGES = 'https://img.logo.dev/'
SIZE = 128
LARGEST = 200_000  # bytes
MISSING_FOR = timedelta(days=90)  # before asking again about a company they don't have
TYPES = {'image/webp', 'image/png', 'image/jpeg'}
PAUSED = 'logos-paused'
_two_at_once = threading.BoundedSemaphore(2)  # a page of results asks for 50, which mustn't hold up the site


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
    """Ask Logo.dev for this company's logo and store the answer. Returns the row, or None if there isn't an answer yet."""
    r = requests.get(API, params={'domain' if _is_site(company) else 'name': ' '.join(company.split())[:200]},
                     headers={'Authorization': f'Bearer {settings.LOGO_DEV_SECRET_KEY}'}, timeout=(3, 8))
    image, kind = b'', ''
    if r.status_code == 200:
        found = (r.json().get('data') or {}).get('url') or ''
        if urlsplit(found).scheme != 'https' or urlsplit(found).hostname != 'img.logo.dev':
            return None
        # requests adds these to the ones already in the link.
        file = requests.get(found, params={'format': 'webp', 'size': SIZE}, timeout=(3, 8))
        kind = file.headers.get('Content-Type', '').split(';')[0].strip().lower()
        if file.status_code != 200 or kind not in TYPES or not 0 < len(file.content) <= LARGEST:
            return None
        image = file.content
    elif r.status_code in (401, 402, 403):  # a wrong key, or out of credits until they renew
        _pause(6 * 3600, f'Logo.dev answered {r.status_code}')
        return None
    elif r.status_code == 429:
        _pause(60, 'too many at once')
        return None
    elif r.status_code != 404:  # 202 means they are still finding it
        return None
    return Logo.objects.update_or_create(company=key(company), defaults={'image': image, 'kind': kind, 'checked_at': timezone.now()})[0]


def stored(company):
    """The stored logo, fetching it the first time. None if there isn't one, whose `image` is empty if there never will be."""
    name = key(company)
    if not name:
        return None
    logo = Logo.objects.filter(company=name).first()
    if logo and (logo.image or logo.checked_at > timezone.now() - MISSING_FOR):
        return logo
    if not settings.LOGO_DEV_SECRET_KEY or cache.get(PAUSED) or not _two_at_once.acquire(blocking=False):
        return None
    try:
        return _fetch(company)
    except (requests.RequestException, ValueError, AttributeError) as e:
        log.warning('No logo for %s: %s', name, type(e).__name__)
        return None
    finally:
        _two_at_once.release()
