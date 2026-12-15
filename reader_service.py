"""Fixed links to the newsroom's verified resources, outside the sourced article text."""
import html
import re
from bs4 import BeautifulSoup

SITE = 'https://msnewsgroup.com'
UNAVAILABLE = re.compile(
    r"\b(?:this |the )?(?:content|page|post|link|video) (?:isn['’]?t available|is (?:not available|unavailable)|not available|unavailable)(?: right now)?\b"
    r"|\b(?:owner only shared it with a small group|changed who can see it or it.s been deleted|"
    r"log (?:in|into facebook) to (?:see|view|continue)|you must log in to continue|"
    r"sorry,? this page isn't available|you don.t have permission to view this (?:content|post))\b",
    re.I)
LOW_VALUE = re.compile(
    r"^(?:mobile uploads|photos? from .+?['’]s post|timeline photos|log in to facebook|facebook|"
    r"see more|sign in|happy (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday))[\s.!]*$", re.I)

def plain(text):
    return ' '.join(BeautifulSoup(html.unescape(text or ''), 'html.parser').stripped_strings)

def source_notice(title, body):
    text = ' '.join(plain(body).split())
    if not text or LOW_VALUE.fullmatch(text):
        return True
    combined = ' '.join((plain(title), text))
    return bool(UNAVAILABLE.search(combined) and
                (len(text.split()) < 90 or re.search(r'\bfacebook\b|small group|who can see it', combined, re.I)))

def courtesy_only(headline, body):
    text = plain(body)
    if len(text.split()) >= 100:
        return False
    courtesy = r'\b(thanks?|expresses gratitude|donates? to|wishes|congratulates?|celebrates birthday)\b'
    action = r'\b(register|sign up|apply|deadline|admission|applications?|open to the public|how to|volunteers? needed|pickup|distribution)\b'
    return bool(re.search(courtesy, headline, re.I) and not re.search(action, text, re.I))

# At most one relevant next step. No query parameters or source-supplied destinations.
GUIDES = [
    (r'boil[- ]water', 'health/mississippi-boil-water-notices', 'Look up a Mississippi boil-water notice'),
    (r'burn ban', 'mississippi-county-burn-bans', 'Check county burn bans'),
    (r'(?:school|district)s? (?:will (?:be )?)?(?:close[ds]?|delays?|dismiss)|school (?:closings?|closures?|delays?|dismissals?)', 'mississippi-school-closings', 'Check your school district’s announcements'),
    (r'(?:storm|tornado|public) shelters?', 'mississippi-storm-shelters', 'Find local storm shelter information'),
    (r'road closures?|lane closures?|detours?|bridge closure|highway closure', 'mississippi-road-closures', 'Check highway closures and detours'),
    (r'river (?:levels?|stages?|flood|forecast)|flood stages?', 'weather/mississippi-river-levels-flood-stages', 'Check river gauges and forecasts'),
    (r'property tax|land records?|parcel maps?', 'mississippi-property-records', 'Find county property records'),
    (r'(?:board of (?:supervisors|aldermen)|city council|school board) (?:will |to )?(?:meet|hold)|public meetings?', 'government/mississippi-public-meeting-notices', 'Find public meeting notices'),
    (r'(?:hiring|job fair|new jobs|job openings?|accepting applications for .{0,40}positions?)', 'mississippi-jobs', 'Search Mississippi job openings'),
    (r'(?:ribbon[- ]cutting|grand opening|opens? (?:a )?(?:new )?(?:shop|store|restaurant))', 'mississippi-business-directory', 'Explore local business openings'),
    (r'(?:parade|festival|workshop|holiday market|tree lighting|christmas market)', 'mississippi-events', 'Browse upcoming Mississippi events'),
    (r'wildlife management areas?|fishing reports?|draw hunts?', 'mississippi-outdoors', 'Find public land maps and fishing reports'),
    (r'school report cards?', 'education/mississippi-school-report-cards', 'Look up Mississippi school report cards'),
    (r'restaurant inspection', 'health/mississippi-restaurant-inspection-grades', 'Search Mississippi restaurant inspection grades'),
]

def reader_link(site, headline, body):
    if not isinstance(site, str) or site.rstrip('/') != SITE:
        return ''
    text = plain(headline + ' ' + body)
    for pattern, path, label in GUIDES:
        if re.search(r'\b(?:' + pattern + r')\b', text, re.I):
            url = f'{SITE}/{path}/'
            if url in body:
                return ''
            return f'<p class="news-guide"><a href="{url}">{label}</a>.</p>'
    return ''
