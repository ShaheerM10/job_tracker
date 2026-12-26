"""Company sizes. JSearch has none, so use Wikidata's employee counts."""
import hashlib
import json
import re
from urllib.parse import urlparse

import requests
from django.core.cache import cache

SMALL_BELOW, LARGE_FROM = 200, 5000  # employees; used by the size buttons on Find Jobs
CACHE_SECONDS = 60 * 60 * 24 * 7

STATED = [
    re.compile(r'(?:over|more than|approximately|about|nearly|around|some|than|with|of|our|~)\s+'
               r'(\d{1,3}(?:,\d{3})+|\d{2,6})\+?\s+(?:\w+\s+)?(?:employees|team members|associates|colleagues)\b', re.I),
    re.compile(r'\b(\d{2,5})\+?[- ]person (?:team|company|startup)\b', re.I),
    re.compile(r'company size:?\s*(?:\d[\d,]*\s*(?:-|–|to)\s*)?(\d[\d,]*)', re.I),
]


def stated_size(description):
    """An employee count the posting itself mentions."""
    for pattern in STATED:
        m = pattern.search(description or '')
        if m:
            return int(m[1].replace(',', ''))
    return None


def _domain(website):
    try:
        host = (urlparse(website or '').hostname or '').lower()
    except ValueError:
        return ''
    host = host.removeprefix('www.')
    return host if re.fullmatch(r'[a-z0-9-]+(\.[a-z0-9-]+)+', host) else ''


def _core(name):
    """Drop endings like "Inc." that Wikidata names usually leave out."""
    return re.sub(r'[,\s]+(?:inc|llc|ltd|limited|corp|corporation|co|plc|gmbh|lp|llp)\.?$', '', name.strip(), flags=re.I)


def _query(companies):
    # json.dumps escapes text the same way SPARQL does.
    names = {n for c in companies for n in (c['name'], _core(c['name'])) if n}
    labels = ' '.join(f'{json.dumps(n)}@{lang}' for n in sorted(names) for lang in ('en', 'mul'))
    sites = ' '.join(f'<{scheme}://{www}{d}{slash}>' for d in sorted({c['domain'] for c in companies if c['domain']})
                     for scheme in ('https', 'http') for www in ('', 'www.') for slash in ('', '/'))
    return f'''SELECT ?item ?name ?site ?employees ?when WHERE {{
  {{ VALUES ?name {{ {labels} }} ?item rdfs:label ?name . }}
  UNION {{ VALUES ?site {{ {sites} }} ?item wdt:P856 ?site . }}
  ?item p:P1128 ?s . ?s ps:P1128 ?employees .
  OPTIONAL {{ ?s pq:P585 ?when . }}
}} LIMIT 2000'''


def _lookup(companies):
    r = requests.post(
        'https://query.wikidata.org/sparql', data={'query': _query(companies)}, timeout=(4, 12),
        headers={'Accept': 'application/sparql-results+json',
                 'User-Agent': 'Trackr/1.0 (https://github.com/ShaheerM10/job_tracker)'})
    r.raise_for_status()
    latest, by_site, by_name = {}, {}, {}
    for row in r.json()['results']['bindings']:
        item = row['item']['value']
        when = row.get('when', {}).get('value', '')
        count = int(float(row['employees']['value']))
        # Keep each company's most recent figure.
        if item not in latest or (when, count) > latest[item]:
            latest[item] = (when, count)
        if 'site' in row:
            by_site.setdefault(_domain(row['site']['value']), set()).add(item)
        if 'name' in row:
            by_name.setdefault(row['name']['value'], set()).add(item)
    out = {}
    for c in companies:
        items = by_site.get(c['domain']) or by_name.get(c['name']) or by_name.get(_core(c['name'])) or ()
        # When several share a name or site, the biggest is usually the one meant.
        out[c['name']] = max((latest[i][1] for i in items), default=0)
    return out


def sizes(companies):
    """[{'name', 'website'}] -> {name: employee count, 0 if unknown}. Never raises."""
    found, todo = {}, {}
    for c in companies:
        name = str(c.get('name') or '').strip()[:200]
        if not name or name in found or name in todo:
            continue
        domain = _domain(str(c.get('website') or ''))
        key = 'company-size:' + hashlib.sha256(f'{name}|{domain}'.encode()).hexdigest()
        cached = cache.get(key)
        if cached is None:
            todo[name] = {'name': name, 'domain': domain, 'key': key}
        else:
            found[name] = cached
    if todo:
        try:
            looked_up = _lookup(list(todo.values()))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            looked_up = {}  # not cached, so the next search tries again
        for name, count in looked_up.items():
            cache.set(todo[name]['key'], count, CACHE_SECONDS)
            found[name] = count
    return found
