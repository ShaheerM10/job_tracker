"""The icon a company's own website gives phones and browsers, which is nearly always its logo on its own background.

Pages choose which addresses are opened here, so only public ones are, and robots.txt and refusals are respected.
"""
import io
import ipaddress
import re
import socket
import threading
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests
from PIL import Image, ImageStat

AGENT = 'Trackr/1.0 (+https://github.com/ShaheerM10/job_tracker)'
SIZE = 128
SMALLEST = 48  # pixels; anything less is blurry
Image.MAX_IMAGE_PIXELS = 20_000_000
_robots, _lock = {}, threading.Lock()


class Refused(Exception):
    """The site can't or doesn't want to be read."""


# ── Reading ──────────────────────────────────────────────────
def _public(host):
    try:
        found = {a[4][0] for a in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        return False
    return bool(found) and all(ipaddress.ip_address(a.split('%')[0]).is_global for a in found)


def fetch(url, limit):
    """(the address it ended at, the body), up to `limit` bytes."""
    until = time.monotonic() + 15
    for _ in range(5):
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or parts.port not in (None, 80, 443) or not parts.hostname or not _public(parts.hostname):
            raise Refused(url)
        with requests.get(url, headers={'User-Agent': AGENT}, timeout=(5, 8), stream=True, allow_redirects=False) as r:
            if r.is_redirect:
                url = urljoin(url, r.headers['Location'])
                continue
            if r.status_code != 200:
                raise Refused(f'{r.status_code} from {url}')
            body = b''
            for piece in r.iter_content(16384):
                body += piece
                if len(body) > limit or time.monotonic() > until:
                    break
            return url, body[:limit]
    raise Refused(f'{url} keeps redirecting')


def _allowed(url):
    parts = urlsplit(url)
    host = f'{parts.scheme}://{parts.netloc}'
    with _lock:
        rules = _robots.get(host)
    if rules is None:
        rules = RobotFileParser()
        try:
            text = fetch(host + '/robots.txt', 200_000)[1].decode('utf-8', 'replace')
        except (Refused, requests.RequestException, ValueError):
            text = ''
        rules.parse([] if '<html' in text[:500].lower() else text.splitlines())
        with _lock:
            if len(_robots) > 2000:
                _robots.clear()
            _robots[host] = rules
    return rules.can_fetch('Trackr', url)


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.icons, self.names, self.theme, self._title = [], [], '', False

    def handle_starttag(self, tag, attrs):
        a = {k: v or '' for k, v in attrs}
        if tag == 'title':
            self._title = True
        elif tag == 'link' and a.get('href'):
            rel = a.get('rel', '').lower().split()
            side = max([int(n) for n in re.findall(r'(\d+)x\d+', a.get('sizes', '').lower())] or [0])
            if any(x.startswith('apple-touch-icon') for x in rel):  # made to fill a square, so it has its background
                self.icons.append((0, -(side or 180), a['href']))
            elif 'icon' in rel and side >= 96:
                self.icons.append((1, -side, a['href']))
            elif 'icon' in rel and not a['href'].lower().split('?')[0].endswith('.svg'):
                self.icons.append((3, -side, a['href']))
        elif tag == 'meta':
            name = (a.get('property') or a.get('name') or '').lower()
            if name in ('og:site_name', 'application-name', 'apple-mobile-web-app-title', 'og:title'):
                self.names.append(a.get('content', ''))
            elif name == 'theme-color':
                self.theme = a.get('content', '').strip()

    def handle_endtag(self, tag):
        if tag == 'title':
            self._title = False

    def handle_data(self, data):
        if self._title:
            self.names.append(data)


# ── Judging ──────────────────────────────────────────────────
def squash(text):
    return re.sub(r'[^a-z0-9]', '', text.lower())


def _colour(text):
    m = re.fullmatch(r'#?([0-9a-f]{3}|[0-9a-f]{6})', text.lower())
    if not m:
        return None
    n = m[1] if len(m[1]) == 6 else ''.join(c * 2 for c in m[1])
    return tuple(int(n[i:i + 2], 16) for i in (0, 2, 4))


def _light(rgb):
    return .299 * rgb[0] + .587 * rgb[1] + .114 * rgb[2]


def tidy(data, theme='', square=True):
    """A clean 128 pixel version, or None if it is too small, blank, or white with nothing behind it."""
    try:
        im = Image.open(io.BytesIO(data), formats=('PNG', 'JPEG', 'WEBP', 'ICO', 'GIF'))
        w, h = im.size
        if min(w, h) < SMALLEST or square and max(w, h) > 1.3 * min(w, h):
            return None
        im = im.convert('RGBA')
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        return None
    im.thumbnail((SIZE, SIZE), Image.LANCZOS)
    alpha = im.getchannel('A')
    seen = alpha.point(lambda a: 255 if a > 40 else 0)
    share = ImageStat.Stat(seen).mean[0] / 255
    if share < .02:
        return None
    behind = (255, 255, 255)
    if share < .97 and _light(ImageStat.Stat(im.convert('RGB'), seen).mean) > 200:  # a white logo needs its colour behind it
        behind = _colour(theme)
        if not behind or _light(behind) > 170:
            return None
    flat = Image.new('RGB', (SIZE, SIZE), behind)
    flat.paste(im, ((SIZE - im.width) // 2, (SIZE - im.height) // 2), im)
    if max(ImageStat.Stat(flat.resize((24, 24))).stddev) < 6:  # one plain colour
        return None
    out = io.BytesIO()
    flat.save(out, 'WEBP', quality=90)
    return out.getvalue()


BAD_PAGE = re.compile(r'for sale|domain (?:name|is)|parked|just a moment|access denied|attention required|are you (?:a )?human|not found|forbidden|coming soon|index of', re.I)


def _theirs(core, domain, names, guessed):
    """Whether this website is the company's: its name is in the address or in what the site calls itself."""
    label = squash(domain.rsplit('.', 2)[0].split('.')[-1] if domain.count('.') > 1 and len(domain.split('.')[-2]) <= 3 else domain.split('.')[-2])
    said = any(len(core) >= 3 and core in squash(n) for n in names)
    if guessed:
        return said and len(core) >= 5
    near = label == core or min(len(label), len(core)) >= 4 and (label in core or core in label)
    return near or said


def icon(core, domain, sure=False, guessed=False):
    """The company's logo from its website, or None. `core` is its name without spaces or "Inc."."""
    try:
        home = f'https://{domain}/'
        if not _allowed(home):
            return None
        at, body = fetch(home, 600_000)
        page = _Page()
        page.feed(body.decode('utf-8', 'replace'))
        if any(BAD_PAGE.search(n) for n in page.names) or not (sure or _theirs(core, domain, page.names, guessed)):
            return None
        tried = 0
        for _, _, href in sorted(page.icons + [(2, 0, '/apple-touch-icon.png')]):
            url = urljoin(at, href)
            if tried == 4 or not url.startswith('http') or not _allowed(url):
                continue
            tried += 1
            try:
                found = tidy(fetch(url, 2_000_000)[1], page.theme)
            except (Refused, requests.RequestException):
                continue
            if found:
                return found
    except (Refused, requests.RequestException, ValueError, AssertionError, IndexError, RecursionError):
        pass
    return None
