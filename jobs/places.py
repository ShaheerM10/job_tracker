"""Work out which country a job is in from the free text companies write."""
import re
from functools import lru_cache
from pathlib import Path

from django.db.models import Q

STATES = {
    'AL': 'Alabama', 'AK': 'Alaska', 'AZ': 'Arizona', 'AR': 'Arkansas', 'CA': 'California', 'CO': 'Colorado', 'CT': 'Connecticut',
    'DE': 'Delaware', 'DC': 'District of Columbia', 'FL': 'Florida', 'GA': 'Georgia', 'HI': 'Hawaii', 'ID': 'Idaho', 'IL': 'Illinois',
    'IN': 'Indiana', 'IA': 'Iowa', 'KS': 'Kansas', 'KY': 'Kentucky', 'LA': 'Louisiana', 'ME': 'Maine', 'MD': 'Maryland',
    'MA': 'Massachusetts', 'MI': 'Michigan', 'MN': 'Minnesota', 'MS': 'Mississippi', 'MO': 'Missouri', 'MT': 'Montana', 'NE': 'Nebraska',
    'NV': 'Nevada', 'NH': 'New Hampshire', 'NJ': 'New Jersey', 'NM': 'New Mexico', 'NY': 'New York', 'NC': 'North Carolina',
    'ND': 'North Dakota', 'OH': 'Ohio', 'OK': 'Oklahoma', 'OR': 'Oregon', 'PA': 'Pennsylvania', 'RI': 'Rhode Island',
    'SC': 'South Carolina', 'SD': 'South Dakota', 'TN': 'Tennessee', 'TX': 'Texas', 'UT': 'Utah', 'VT': 'Vermont', 'VA': 'Virginia',
    'WA': 'Washington', 'WV': 'West Virginia', 'WI': 'Wisconsin', 'WY': 'Wyoming',
}


def _any(names):
    return re.compile(r'(?<!\w)(?:' + '|'.join(re.escape(n.strip()) for n in names.split(',')) + r')(?!\w)', re.I)


ELSEWHERE = {
    'ca': _any('canada,ontario,quebec,québec,british columbia,alberta,toronto,vancouver,montreal,montréal,ottawa,calgary,waterloo,edmonton,mississauga'),
    'gb': _any('united kingdom,uk,england,scotland,wales,great britain,london,manchester,edinburgh,bristol,cambridge uk,oxford,leeds,glasgow,belfast'),
    'ie': _any('ireland,dublin,cork,galway'), 'de': _any('germany,deutschland,berlin,munich,münchen,hamburg,frankfurt,cologne,stuttgart'),
    'fr': _any('france,paris,lyon,grenoble,toulouse'), 'nl': _any('netherlands,amsterdam,rotterdam,utrecht,eindhoven'),
    'es': _any('spain,madrid,barcelona,valencia'), 'it': _any('italy,milan,rome,turin'),
    'ae': _any('uae,united arab emirates,dubai,abu dhabi'), 'sa': _any('saudi arabia,riyadh,jeddah'), 'pk': _any('pakistan,karachi,lahore,islamabad'),
    'in': _any('india,bangalore,bengaluru,hyderabad,mumbai,delhi,new delhi,gurgaon,gurugram,pune,chennai,noida,kolkata'),
    'sg': _any('singapore'), 'au': _any('australia,sydney,melbourne,brisbane,perth,canberra,adelaide'), 'nz': _any('new zealand,auckland,wellington'),
    'xx': _any('mexico,mexico city,brazil,são paulo,sao paulo,argentina,buenos aires,colombia,bogota,bogotá,chile,peru,costa rica,poland,warsaw,krakow,'
               'portugal,lisbon,sweden,stockholm,norway,oslo,denmark,copenhagen,finland,helsinki,switzerland,zurich,zürich,geneva,austria,vienna,belgium,'
               'brussels,czech republic,czechia,prague,romania,bucharest,hungary,budapest,greece,athens,turkey,istanbul,ukraine,kyiv,serbia,belgrade,'
               'croatia,bulgaria,sofia,estonia,lithuania,latvia,israel,tel aviv,egypt,cairo,nigeria,lagos,kenya,nairobi,south africa,cape town,'
               'japan,tokyo,osaka,china,beijing,shanghai,shenzhen,hong kong,taiwan,taipei,hsinchu,korea,south korea,seoul,philippines,manila,'
               'vietnam,hanoi,ho chi minh city,thailand,bangkok,malaysia,kuala lumpur,indonesia,jakarta,qatar,doha,luxembourg,emea,apac,latam,europe'),
}
US = re.compile(
    r'(?<!\w)(?:USA?|U\.S\.A?\.?)(?!\w)|,\s*(?:' + '|'.join(STATES) + r')(?!\w)|^\s*(?:' + '|'.join(STATES) + r')\s*$|(?<!\w)(?i:united states|'
    + '|'.join(STATES.values()) + '|san francisco|bay area|nyc|los angeles|san diego|san jose|palo alto|mountain view|menlo park|sunnyvale|'
    'santa clara|redwood city|south san francisco|oakland|berkeley|seattle|bellevue|redmond|kirkland|portland|austin|dallas|houston|san antonio|'
    'denver|boulder|chicago|boston|cambridge|philadelphia|pittsburgh|atlanta|miami|tampa|orlando|charlotte|raleigh|durham|nashville|detroit|'
    'ann arbor|minneapolis|st\\. louis|kansas city|salt lake city|phoenix|scottsdale|las vegas|brooklyn|manhattan|arlington|reston|mclean|'
    'baltimore|columbus|cincinnati|cleveland|indianapolis|milwaukee|el segundo|hawthorne|long beach|irvine|santa monica|costa mesa)(?!\\w)')
CODES = {'usa': 'us', 'united states': 'us', 'united states of america': 'us', 'uk': 'gb', 'united kingdom': 'gb', 'canada': 'ca',
         'germany': 'de', 'france': 'fr', 'india': 'in', 'ireland': 'ie', 'netherlands': 'nl', 'spain': 'es', 'italy': 'it',
         'singapore': 'sg', 'australia': 'au', 'new zealand': 'nz', 'pakistan': 'pk', 'saudi arabia': 'sa', 'united arab emirates': 'ae'}


STATE_AT_END = re.compile(r"[a-z.](?:\s+|-)(?:" + '|'.join(STATES) + r')(?:\s+\d{5}(?:-\d{4})?)?\s*$')
VAGUE = re.compile(r'remote|anywhere|hybrid|distributed|on-?site|in-?office|multiple|various|flexible|global|world|locations?\b|^\W*n/?a\W*$', re.I)
UNSURE = '?'


@lru_cache(1)
def _cities():
    towns = {}
    for line in (Path(__file__).parent / 'cities.txt').read_text(encoding='utf-8').splitlines():
        if not line.startswith('#'):
            code, *names = line.split('|')
            towns.update(dict.fromkeys(names, code))
    return towns


def _town(part):
    """The country of the first town named in the text."""
    for piece in re.split(r'\s*[,()\-–—:]\s*', part.lower()):
        words = piece.split()
        # "Dayton Main Campus" and "Greater Dayton" both hold a town's name, so try the longest runs of words first.
        for size in range(min(len(words), 3), 0, -1):
            for i in (range(len(words) - size + 1) if len(words) <= 4 else (0,)):
                code = _cities().get(' '.join(words[i:i + size]))
                if code and (size == len(words) or size > 1 or i == 0):
                    return code
    return ''


@lru_cache(200_000)
def countries_in(location, hint=''):
    """',us,ca,' for the countries named, '' for remote jobs that don't say where, or UNSURE."""
    hint = hint.strip().lower()
    hint = CODES.get(hint, hint if hint in {'us', *ELSEWHERE} else 'xx' if hint else '')
    codes, unsure = set(), False
    for part in re.split(r'[;|/•]|\bor\b', location):
        if not part.strip():
            continue
        code = next((c for c, p in ELSEWHERE.items() if p.search(part)), None)
        if (US.search(part) or STATE_AT_END.search(part)) and (
                not code or re.search(r'(?<!\w)(?:USA?|United States)(?!\w)', part) or code in ('xx', 'gb')
                and re.search(r',\s*(?:' + '|'.join(STATES) + r')(?!\w)', part)):
            code = 'us'
        code = code or hint or _town(part)
        if code:
            codes.add(code)
        elif not VAGUE.search(part):
            unsure = True
    if codes:
        return f",{','.join(sorted(codes))},"
    return f',{hint},' if hint else UNSURE if unsure else ''


def place_query(text, country):
    """Match a typed city or state, treating 'CA' and 'California' as the same place."""
    text = text.strip()
    if country == 'us' and text.lower() in ('us', 'usa', 'united states', 'u.s.', 'america'):
        return Q()
    query = Q()
    for part in (p.strip() for p in text.split(',')):
        if not part:
            continue
        short = part.upper() if part.upper() in STATES else next((k for k, v in STATES.items() if v.lower() == part.lower()), '')
        if country == 'us' and short:
            match = Q(location__regex=rf'(^|[ ,/(-]){short}($|[ ,/;)-])') | Q(location__icontains=STATES[short])
            if short == 'NY':
                match |= Q(location__icontains='nyc')
            query &= match
        elif part.lower() in ('nyc', 'new york city'):
            query &= Q(location__icontains='new york') | Q(location__icontains='nyc')
        else:
            query &= Q(location__icontains=part)
    return query
