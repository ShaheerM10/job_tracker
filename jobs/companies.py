"""How companies are ordered in Find jobs. An opinion, so edit the lists to taste."""
import re


def _names(text):
    return {n.strip() for n in text.replace('\n', ',').split(',') if n.strip()}


# Shown first.
TOP = _names('''
google, alphabet, google deepmind, deepmind, youtube, waymo, apple, microsoft, github, amazon, amazon web services, aws,
meta, facebook, instagram, netflix, nvidia, openai, anthropic, xai, tesla, spacex, stripe, databricks, snowflake,
airbnb, uber, linkedin, salesforce, adobe, figma, notion, ramp, coinbase, palantir, scale ai, anduril, plaid, linear,
vercel, cursor, anysphere, perplexity, cohere, hugging face, mistral ai, bytedance, tiktok, spotify, doordash, block,
square, cloudflare, datadog, mongodb, jane street, citadel, citadel securities, two sigma, hudson river trading, d e shaw,
jump trading, optiver, imc, drw, goldman sachs, jpmorgan, jpmorgan chase, j p morgan, morgan stanley, blackrock, blackstone,
mckinsey, bain, boston consulting, bcg
''')
# Well-known employers, shown next.
STRONG = _names('''
oracle, ibm, intel, amd, qualcomm, broadcom, cisco, vmware, sap, servicenow, workday, intuit, atlassian, shopify, paypal,
ebay, etsy, pinterest, reddit, snap, x, discord, slack, zoom, dropbox, box, twilio, okta, crowdstrike, palo alto networks,
zscaler, splunk, elastic, confluent, hashicorp, gitlab, docker, unity, roblox, epic games, electronic arts, riot games,
activision blizzard, robinhood, affirm, klarna, brex, chime, sofi, wise, revolut, gusto, rippling, deel, airtable, asana,
canva, miro, grammarly, duolingo, coursera, instacart, lyft, wayfair, zillow, redfin, expedia, booking, tripadvisor,
capital one, american express, visa, mastercard, bank of america, citi, citigroup, wells fargo, fidelity,
fidelity investments, charles schwab, vanguard, state street, bloomberg, s and p global, moodys, msci, nasdaq, deloitte,
pwc, ey, kpmg, accenture, booz allen hamilton, walmart, target, costco, home depot, best buy, nike, disney,
the walt disney company, warner bros discovery, comcast, nbcuniversal, sony, samsung, siemens, bosch, general electric,
ge aerospace, honeywell, boeing, lockheed martin, northrop grumman, raytheon, rtx, general motors, ford, toyota, rivian,
lucid, cruise, johnson and johnson, pfizer, moderna, merck, eli lilly, abbvie, amgen, genentech, novartis, roche,
unitedhealth, optum, cvs health, kaiser permanente, mayo clinic, cleveland clinic, procter and gamble, unilever, pepsico,
coca cola, starbucks, mcdonalds, fedex, ups, delta air lines, united airlines, american airlines, at and t, verizon,
t mobile, cohesity, rubrik, samsara, toast, hubspot, zendesk, docusign, squarespace, cerebras, groq, coreweave, together ai,
runway, elevenlabs, sierra, glean, harvey, retool, supabase, replit, webflow, mercury, benchling, flexport, faire
''')
# Staffing agencies and resellers: the real employer is usually hidden, so they go last.
AGENCIES = _names('''
robert half, teksystems, insight global, randstad, randstad digital, adecco, manpower, manpowergroup, kelly, kelly services,
aerotek, apex systems, kforce, jobot, cybercoders, motion recruitment, beacon hill, beacon hill staffing, actalent, modis,
akkodis, collabera, mindlance, dice, lensa, jobgether, revature, synergisticit, crossover, turing, toptal, bairesdev,
diverse lynx, artech, judge, the judge, hays, michael page, experis, volt, harnham, talentify, jobs via dice, ladders,
hirewell, vaco, addison, softworld, compunnel, intelliswift, pyramid consulting, russell tobin, dataannotation, braintrust
''')
ENDINGS = {'inc', 'llc', 'ltd', 'limited', 'corp', 'corporation', 'co', 'company', 'plc', 'gmbh', 'lp', 'llp', 'com',
           'platforms', 'technologies', 'technology', 'group', 'usa', 'us', 'careers', 'labs', 'and'}


def tier(company):
    """3 top, 2 well known, 0 staffing agency. None for everyone else, who are ordered by size."""
    words = re.sub(r"['’.]", lambda m: ' ' if m[0] == '.' else '', company.lower().replace('&', ' and '))
    words = re.sub(r'[^a-z0-9]+', ' ', words).split()
    while words:
        name = ' '.join(words)
        for value, names in ((3, TOP), (2, STRONG), (0, AGENCIES)):
            if name in names:
                return value
        if words[-1] not in ENDINGS:
            break
        words.pop()
    if re.search(r'\b(staffing|recruiting|recruitment|talent solutions)\b', company, re.I):
        return 0
    return None
