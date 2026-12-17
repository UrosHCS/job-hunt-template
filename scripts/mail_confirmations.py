#!/usr/bin/env python3
"""Record submitted applications from their Gmail confirmations (read-only IMAP).

A confirmation mail is recorded through jobs.record_applied only when it comes from the employer
(not forwarded, not an agency), matches exactly one ad (by ad URL, by the role title it names, or as the
company's only live ad when it names no role), that ad's status is preparing, and its folder's ad.toml has a
prepared date at most 7 days before the mail (apply-batch runs jobs.py prepare before every submit). A rejection from the employer is recorded through jobs.set_status
('rejected (company)') only when it matches exactly one row that is applied, interview or no-response. Everything
else (other matches, reminders for unsent applications, doubtful rejections, interview invites) is
printed as a proposal with the jobs.py command to run; nothing else is written.

  python3 scripts/mail_confirmations.py [--since YYYY-MM-DD] [--dry-run]
  python3 scripts/mail_confirmations.py --eml-dir DIR [--root DIR]   # local .eml files, no credentials
"""
from __future__ import annotations

import argparse
import datetime
import email
import email.policy
import email.utils
import imaplib
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from typing import NamedTuple
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jobs  # noqa: E402

KEYCHAIN_SERVICE = 'job-hunt-gmail'  # the service name in the macOS Keychain and in libsecret
USER_ENV = 'JOB_HUNT_GMAIL_USER'
PASSWORD_ENV = 'JOB_HUNT_GMAIL_PASSWORD'
IMAP_HOST = 'imap.gmail.com'
SETUP_HELP = f"""no Gmail credentials found.
Set them up once:
  1. Turn on 2-Step Verification for the Google account, then create an app password at
     https://myaccount.google.com/apppasswords (Gmail keeps IMAP on).
  2. Run python3 scripts/setup.py --only mail. It writes [mail] store and user to workspace/config.toml
     and stores the password where the store keeps it:
       keychain (macOS, the default): security add-generic-password -U -s {KEYCHAIN_SERVICE} -a <gmail address> -w
       secret-tool (Linux): secret-tool store --label='job-hunt Gmail app password' service {KEYCHAIN_SERVICE} account <gmail address>
       env: read -s {PASSWORD_ENV} && export {PASSWORD_ENV}, in the shell that runs this script
     Each command reads the password itself, so it never lands in shell history or a file.
  3. Optional: export {USER_ENV}=<gmail address> to override the configured account.
Or run on saved mails without credentials: --eml-dir DIR"""

# Gmail search (X-GM-RAW) for mails worth parsing; the server filters, so the mailbox is never downloaded.
GMAIL_QUERY = ('-from:me (subject:(application OR applying OR applied OR interview OR interest) '
               'OR from:(ashbyhq.com OR greenhouse OR lever.co OR workable OR jobs-noreply@linkedin.com '
               'OR smartrecruiters OR teamtailor OR personio OR recruitee OR breezy OR join.com))')

CONFIRMATION, REJECTION, INTERVIEW, INCOMPLETE, OTHER = 'confirmation', 'rejection', 'interview', 'incomplete', 'other'

# classify: the first kind with a matching pattern wins. Rejections, invites and reminders for an
# unsent application often also say "thank you for applying", so they come before confirmations.
# Patterns run on lowercased subject + body.
KIND_PATTERNS = [
    (REJECTION, [
        r"decided (?:not to|to not) (?:move|proceed|progress|go|continue|pursue)\b",
        r"decided to (?:move forward|proceed|go ahead|continue|progress) with (?:other|another|a different)\b",
        r"(?:move|moving|proceed|proceeding|go|going) (?:forward|ahead) with (?:other|another|different) "
        r"(?:candidate|applicant|profile)",
        r"pursu(?:e|ing) (?:other|another) (?:candidate|applicant)",
        r"(?:will not|won't|not) (?:be )?(?:moving|taking) (?:forward|your application)",
        r"(?:will not|won't|not) be (?:proceeding|progressing|continuing)\b",
        r"(?:unable to|not able to|cannot|can't|will not|won't) (?:progress|proceed|move forward)(?:ing)? "
        r"(?:with )?your (?:application|candidacy)",
        r"we regret to inform",
        r"decision (?:not to|to not) (?:move|proceed|progress|go|continue|pursue)\b",
        r"(?:shortlisted|selected|chosen|identified) other (?:candidate|applicant|profile)s?\b",
        r"unfortunately,? (?:after careful consideration|on this occasion|we(?:'ve| have) decided|"
        r"we will not|we won't|your application was not)",
        r"(?:position|role|vacancy) (?:has|have) (?:now |already )?been filled",
        r"(?:have|has) not been (?:selected|successful|shortlisted)",
        r"your application (?:was|has been) (?:unsuccessful|declined|rejected)",
    ]),
    (INTERVIEW, [
        r"(?:like|love|happy|pleased|excited|delighted) to (?:invite|schedule|set up|arrange|book|"
        r"move (?:you )?forward|have a (?:call|chat|conversation))",
        r"invite you (?:to|for) (?:a|an|the|our)\b",
        r"please (?:book|schedule|pick|choose|select) (?:a |your )?(?:time|slot|interview|call)",
        r"(?:share|send) (?:me |us )?your availability",
        r"next step (?:is|will be|would be) (?:a|an) (?:call|interview|chat|conversation|technical)",
        r"calendly\.com/",
    ]),
    # An application that was started, saved or half done: never a submit. Only counts when the mail
    # is about an application (APPLICATION_RE), so "your seat is saved" stays a webinar.
    (INCOMPLETE, [
        r"\bincomplete\b",
        r"\b(?:not|n't) (?:yet )?(?:been )?(?:complete|completed|submitted|finished)\b",
        r"\b(?:have|has) not (?:yet )?(?:been )?received your application",
        r"\bdraft\b",
        r"\bsaved (?:as a )?draft|\bsaved your (?:application|progress)|\bapplication (?:has been |was |is )?saved\b",
        r"\bone more step",
        r"\bfinish(?:ing)? (?:your|it|the|this|applying)\b",
        r"\bfinali[sz]e your application",
        r"\b(?:complete|continue|resume|submit) (?:your|the|this) (?:application|assessment|form)",
        r"\bstart(?:ed|ing)? (?:an|your) application",
        r"\bpick up where|\bwhere you left off",
    ]),
    # Each needs an application noun: "thanks for your interest in" alone is a webinar or a talent pool.
    (CONFIRMATION, [
        r"thank(?:s| you) for (?:applying|your application|your candidacy|(?:submitting|completing) your application)",
        r"(?:received|got) your (?:application|candidacy)",
        r"application (?:has been |was )?(?:successfully )?(?:received|submitted)",
        r"your application (?:to|for|was sent to|has been sent)\b",
        r"application (?:confirmation|received)",
        # Serbian: "Hvala na prijavi", "Vašu prijavu smo primili", "prijava je primljena".
        r"hvala (?:vam )?na prijavi",
        r"hvala (?:vam )?(?:što|sto) ste se prijavili",
        r"prijav[ua] smo (?:uspešno |uspesno )?primili",
        r"prijava (?:je )?(?:uspešno |uspesno )?primljena",
    ]),
]
KIND_RES = [(kind, [re.compile(p) for p in pats]) for kind, pats in KIND_PATTERNS]
# Receipts that echo the submitted form ("here's a copy of your application data"): the copy holds
# the candidate's own words ("I would love to have a chat"), so classify reads only the text before it.
APPLICATION_COPY_RE = re.compile(r"(?:here(?:'s| is) )?a copy of your (?:application|submission)")
APPLICATION_RE = re.compile(r"\bappl(?:y|ied|ying|ication)|\bprijav")
FORWARDED_RE = re.compile(r"^(?:fwd?|fw):|-{5,} ?forwarded message|^begin forwarded message", re.I | re.M)
# A recruiter or job board passing the application on to its client, never the employer itself.
AGENCY_NAMES = {'hays', 'jobgether', 'randstad', 'adecco', 'michaelpage', 'pagepersonnel', 'roberthalf',
                'manpower', 'experis', 'toptal', 'andela', 'wellfound', 'otta', 'welcometothejungle', 'jobot',
                'infostud', 'helloworld'}
AGENCY_RE = re.compile(r"on behalf of|our client|applying through|applied through|sent to the employer|"
                       r"forwarded to (?:our|the) (?:consultant|recruiter|client|employer)", re.I)
# Recommendation blocks ("Jobs similar to ...") link to other ads and name other companies; the mail's
# own content ends where the first one starts.
RECOMMENDATIONS_RE = re.compile(
    r"jobs? similar to|similar jobs|recommended (?:for you|jobs)|jobs you may (?:be interested in|like)|"
    r"you may also like|more jobs (?:like|for you)|people (?:also )?(?:viewed|applied)|top job picks", re.I)

# Senders that are an ATS, a job board or a mail host, never the employer.
ATS_NAMES = {'ashby', 'ashbyhq', 'greenhouse', 'greenhousemail', 'lever', 'workable', 'workablemail',
             'linkedin', 'smartrecruiters', 'teamtailor', 'personio', 'recruitee', 'breezy', 'breezyhr',
             'join', 'bamboohr', 'jobvite', 'icims', 'workday', 'myworkday', 'pinpoint', 'pinpointhq',
             'homerun', 'gmail', 'googlemail', 'google', 'outlook', 'hotmail', 'mailgun', 'sendgrid'}
NON_EMPLOYER_PARTS = re.compile(r'^(?:via|client|recruiter|yc|an?\s)|unnamed|startup|start-up', re.I)
ROLE_WORD_RE = re.compile(r'\b(?:engineer|developer|architect|programmer|sre|devops)\b', re.I)
# Words that make a mail name a role; wider than ROLE_WORD_RE, which must not drop company aliases
# such as 'Acme Engineering'.
ROLE_LIKE_RE = re.compile(r'\b(?:engineers?|engineering|developer|architect|programmer|sre|devops|lead|manager|'
                          r'head|consultant|analyst|scientist|designer|product|director|specialist|administrator)\b',
                          re.I)
# Where a mail names the role: "for the X role", "position of X", "application for X", "Position: X".
_ROLE_TAIL = r'(?P<role>[^\n!?]{3,120})'
ROLE_PHRASE_RES = [re.compile(p, re.I) for p in (
    r'\b(?:for|to|as) the (?P<role>[^\n.!?]{3,120}?) (?:role|position|job|opening|vacancy)\b',
    r'\b(?:application|applying|applied) (?:for|as) (?:the )?(?:(?:position|role) of )?' + _ROLE_TAIL,
    r'\bposition of ' + _ROLE_TAIL,
    r'\b(?:position|role|job title|vacancy)\s*:\s*' + _ROLE_TAIL,
    r'\b(?:na|za) poziciju ' + _ROLE_TAIL,
)]
# A role phrase ends at a sentence end or where the sentence goes on ("... and our team will", "... at Acme").
ROLE_PHRASE_END_RE = re.compile(r'[.!?;:](?:\s|$)|\s+(?:and|at|with|has|have|had|was|were|is|will|we|our|in|from|'
                                r'which|that|needs|requires|role|position|job|opening|vacancy)\b', re.I)
SUBJECT_ROLE_RE = re.compile(r'(?::|\s[–—-])\s+(?P<role>.+)$')
# Body phrases after which the company name follows: "applying to Acme", "role at Acme".
BODY_COMPANY_RE = re.compile(
    r"\b(?:applying|applied|application|interest|position|role|opportunity|team|career|careers|join)\s+"
    r"(?:to|at|with|in|for|from)\s+(?:the\s+team\s+at\s+|joining\s+|working\s+(?:at|with)\s+)?", re.I)
ROLE_STOPWORDS = {'and', 'or', 'the', 'of', 'for', 'in', 'at', 'to', 'an', 'with', 'm', 'f', 'd', 'w', 'x',
                  'h', 'a', 'on'}
# Words every engineering title shares, and places; a role is told apart by the rest. Seniority
# ('senior', 'staff') and specialty ('backend') count: 'Staff X' is not 'Senior X'.
GENERIC_ROLE_WORDS = {'software', 'engineer', 'engineers', 'developer'}
LOCATION_WORDS = {'remote', 'hybrid', 'onsite', 'serbia', 'belgrade', 'beograd', 'novi', 'sad', 'europe', 'emea',
                  'eu', 'worldwide', 'global', 'anywhere', 'us', 'usa', 'uk', 'cet'}
LIVE_DECISIONS = ('OPEN', 'APPLIED')


@dataclass(frozen=True)
class Mail:
    sender_name: str
    sender_addr: str
    subject: str
    date: str | None  # YYYY-MM-DD in local time
    message_id: str
    body: str  # plain text (HTML stripped when there is no plain part), cut before any recommendation block
    links: tuple = ()  # hrefs and bare URLs in the text parts, before any recommendation block


class Match(NamedTuple):
    verdict: str  # exact | ambiguous | none
    rows: list
    why: str


class MailError(Exception):
    """Credentials or IMAP failure; the message is safe to print."""


# ---------------------------------------------------------------- parse

class _HTMLText(HTMLParser):
    BLOCK = {'p', 'div', 'br', 'tr', 'li', 'h1', 'h2', 'h3', 'h4', 'table', 'section'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.links, self._skip, self._done = [], [], 0, False

    def handle_starttag(self, tag, attrs):
        if self._done:
            return
        if tag in ('script', 'style', 'head'):
            self._skip += 1
        if tag in self.BLOCK:
            self.parts.append('\n')
        href = dict(attrs).get('href')
        if tag == 'a' and href:
            self.links.append(href)

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'head'):
            self._skip = max(0, self._skip - 1)
        if tag in self.BLOCK:
            self.parts.append('\n')

    def handle_data(self, data):
        if self._skip or self._done:
            return
        cut = RECOMMENDATIONS_RE.search(data)
        if cut:
            data, self._done = data[:cut.start()], True
        self.parts.append(data)


def _html_to_text(html):
    p = _HTMLText()
    p.feed(html)
    text = re.sub(r'[ \t\xa0]+', ' ', ''.join(p.parts))
    return re.sub(r'\s*\n\s*', '\n', text).strip(), p.links


def _part_text(part):
    try:
        return part.get_content()
    except (LookupError, UnicodeError, AssertionError):
        return (part.get_payload(decode=True) or b'').decode('utf-8', 'replace')


def parse(raw):
    """Raw RFC 822 bytes -> Mail."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    try:
        addr = msg['From'].addresses[0]
        name, sender = addr.display_name, addr.addr_spec
    except (AttributeError, IndexError, TypeError):
        name, sender = email.utils.parseaddr(str(msg.get('From', '')))
    try:
        day = email.utils.parsedate_to_datetime(str(msg['Date'])).astimezone().date().isoformat()
    except (TypeError, ValueError):
        day = None
    links, plain, html = [], None, None
    for part in msg.walk():
        ctype = part.get_content_type()
        if part.get_content_disposition() == 'attachment' or ctype not in ('text/plain', 'text/html'):
            continue
        content = _part_text(part)
        if ctype == 'text/plain':
            content = RECOMMENDATIONS_RE.split(content, maxsplit=1)[0]
            plain = plain if plain is not None else content
            links += re.findall(r'https?://[^\s<>")\]]+', content)
        else:
            text, hrefs = _html_to_text(content)
            html = html if html is not None else text
            links += hrefs
    return Mail(sender_name=str(name or '').strip(), sender_addr=str(sender or '').strip().lower(),
                subject=re.sub(r'\s+', ' ', str(msg.get('Subject', ''))).strip(), date=day,
                message_id=str(msg.get('Message-ID', '')).strip().strip('<>'),
                body=(plain if plain is not None else html or '').strip(), links=tuple(links))


# ---------------------------------------------------------------- classify

def _norm(text):
    return re.sub(r'\s+', ' ', text.replace('’', "'")).lower()


def classify(mail):
    text = _norm(f'{mail.subject}\n{mail.body}')
    text = APPLICATION_COPY_RE.split(text, 1)[0]
    for kind, res in KIND_RES:
        if kind == INCOMPLETE and not APPLICATION_RE.search(text):
            continue
        if any(r.search(text) for r in res):
            return kind
    return OTHER


# ---------------------------------------------------------------- match

def _loose(s):
    return re.sub(r'[\W_]+', '', s.lower())


def _aliases(company):
    """Names a mail may use for this company: 'Mingle (via QZ)' -> Mingle, QZ. The first is jobs.parent_name."""
    base = jobs.parent_name(company)
    names = [base, re.split(r'\s+[–-]\s+', base)[0]]
    for part in re.findall(r'\(([^)]*)\)', company):
        part = re.sub(r'^(?:via|recruiter for)\s+', '', part.strip(), flags=re.I)
        if not NON_EMPLOYER_PARTS.search(part):
            names.append(part)
    out = []
    for n in names:
        n = n.strip()
        if (n and n not in out and _loose(n) not in ATS_NAMES and not ROLE_WORD_RE.search(n)
                and (len(n) > 2 or n.isupper())):
            out.append(n)
    return out


def _alias_re(alias):
    # Short names ('Pod', 'Surf', 'QZ') match only with their exact case; longer ones in any case.
    flags = 0 if len(alias) <= 4 else re.I
    return re.compile(r'(?<!\w)' + re.escape(alias) + r'(?!\w)', flags)


def _companies_in(text, by_company, at_start=False):
    found = set()
    low = text.lower()
    for company, aliases in by_company.items():
        for a in aliases:
            if a.lower() in low:
                m = _alias_re(a).search(text)
                if m and (not at_start or m.start() == 0):
                    found.add(company)
                    break
    return found


def _domain_companies(addr, by_company):
    parts = addr.rpartition('@')[2].split('.')
    if len(parts) < 2 or _loose(parts[-2]) in ATS_NAMES:
        return set()
    keys = {_loose(parts[-2]), _loose(''.join(parts[-2:]))}
    return {c for c, aliases in by_company.items() if any(_loose(a) in keys for a in aliases)}


def _body_companies(body, by_company):
    found = set()
    for m in BODY_COMPANY_RE.finditer(body):
        found |= _companies_in(body[m.end():m.end() + 80], by_company, at_start=True)
    return found


def _ad_ids(url):
    """Distinctive ids in an ad URL (Ashby/Lever UUID, Greenhouse/LinkedIn number, gh_jid...)."""
    u = urlsplit(url.strip())
    segs = [s for s in u.path.split('/') if s and s.lower() not in ('application', 'apply', 'view')]
    ids = [v for k, v in parse_qsl(u.query) if k.lower() in ('gh_jid', 'jobid', 'id')]
    if segs:
        last = segs[-1]
        lead = re.match(r'(\d{6,})-', last)
        ids.append(lead.group(1) if lead else last)
    return [i for i in ids if len(i) >= 7 and re.search(r'\d', i)]


def _has_id(text, ad_id):
    # Whole tokens only: '7569171' must not match inside a tracking number like '1756917120'.
    return re.search(r'(?<![a-z0-9])' + re.escape(ad_id) + r'(?![a-z0-9])', text, re.I)


def _role_key(role):
    """The words that tell a role apart: 'Tech Lead (Node&React) - Serbia' -> {tech, lead}."""
    t = re.sub(r'\([^)]*\)', ' ', role.lower())
    t = re.sub(r'\b(full|back|front)[\s-]+(stack|end)\b', r'\1\2', t)
    words = {'senior' if w == 'sr' else w for w in re.findall(r'\w+', t)}
    return frozenset(words - ROLE_STOPWORDS - GENERIC_ROLE_WORDS - LOCATION_WORDS)


def _role_phrases(mail):
    """Role titles the mail names, from its body and its subject ("Application received: X")."""
    found = []
    for text in (mail.subject, mail.body):
        for r in ROLE_PHRASE_RES:
            found += [m.group('role') for m in r.finditer(text)]
    sub = SUBJECT_ROLE_RE.search(mail.subject)
    if sub:
        found.append(sub.group('role'))
    out = []
    for phrase in found:
        phrase = ROLE_PHRASE_END_RE.split(phrase, maxsplit=1)[0].strip(' ,:-–—')
        if ROLE_LIKE_RE.search(phrase) and phrase not in out:
            out.append(phrase)
    return out


def _without_companies(text, companies):
    for c in companies:
        for a in _aliases(c):
            text = re.sub(re.escape(a), ' ', text, flags=re.I)
    return text


def _live(row):
    return row['decision'] in LIVE_DECISIONS


def match(mail, ads):
    """Which ad is this mail about? exact = one live row; ambiguous = several (or one doubtful)."""
    text = f'{mail.subject}\n{mail.body}\n' + '\n'.join(mail.links)
    by_id = [r for r in ads if any(_has_id(text, i) for i in _ad_ids(r['url']))]
    if len(by_id) == 1:
        if _live(by_id[0]):
            return Match('exact', by_id, 'ad URL in the mail')
        return Match('ambiguous', by_id, 'ad URL in the mail is a ruled-out (DO NOT APPLY) row')

    by_company = {}
    for r in ads:
        by_company.setdefault(r['company'], _aliases(r['company']))
    companies = set()
    for source in (lambda: _companies_in(mail.sender_name, by_company),
                   lambda: _companies_in(mail.subject, by_company),
                   lambda: _domain_companies(mail.sender_addr, by_company),
                   lambda: _body_companies(mail.body, by_company)):
        companies = source()
        if companies:
            break
    if not companies:
        return Match('none', [], 'no tracked company named in sender, subject or body')

    rows = [r for r in ads if r['company'] in companies]
    live = [r for r in rows if _live(r)]
    if not live:
        return Match('ambiguous', rows, 'only ruled-out (DO NOT APPLY) rows for this company')
    phrases = _role_phrases(mail)
    if phrases:
        keys = {_role_key(p) for p in phrases}
        if len(keys) > 1:
            return Match('ambiguous', live, f"the mail names more than one role: {' / '.join(phrases)}")
        [key] = keys
        hits = [r for r in rows if _role_key(r['role']) == key]
        if not hits:
            return Match('ambiguous', live, f'the mail names a role no tracked row has: {phrases[0]}')
        if len(hits) > 1:
            return Match('ambiguous', hits, f'{len(hits)} tracked rows have the role named in the mail')
        if not _live(hits[0]):
            return Match('ambiguous', hits, 'the role named in the mail is a ruled-out (DO NOT APPLY) row')
        return Match('exact', hits, 'role named in the mail')
    if ROLE_LIKE_RE.search(_without_companies(f'{mail.subject}\n{mail.body}', companies)):
        return Match('ambiguous', live, 'the mail mentions a role but no role title could be read from it')
    if len(live) == 1:
        return Match('exact', live, 'only tracked row for the company, and the mail names no role')
    return Match('ambiguous', live, f'{len(live)} tracked rows, the mail names no role')


# ---------------------------------------------------------------- actions

@dataclass
class Outcome:
    mail: Mail
    kind: str
    # recorded | would-record | already | rejected | would-reject | already-rejected | proposal | incomplete |
    # rejection | interview | ignored
    group: str
    match: Match = None
    notes: list = field(default_factory=list)


PREPARED_MAX_DAYS = 7


def _record_blocker(row, root, mail):
    """Why a confirmation for this row must not be recorded automatically, or None.
    Only an ad with status preparing, whose folder's ad.toml was prepared at most PREPARED_MAX_DAYS before the
    mail, is one the candidate was about to submit; an older prepared folder is a form never sent."""
    if row['decision'] != 'OPEN':
        return f"the row is {row['status']} ({row['decision']})"
    if not row.get('folder'):
        return 'the ad has no folder (jobs.py prepare makes one)'
    if row['status'] != 'preparing':
        return f"the ad is {row['status']}, not preparing"
    toml = os.path.join(root, 'pipeline', row['folder'], 'ad.toml')
    try:
        prepared = jobs.read_ad_toml(toml).get('prepared', '').strip()
    except (OSError, ValueError) as e:
        return f"{row['folder']}/ad.toml is unreadable ({e})"
    try:
        prepared = datetime.date.fromisoformat(prepared)
    except ValueError:
        return f"{row['folder']}/ad.toml has no prepared date (YYYY-MM-DD)"
    if not mail.date:
        return 'the mail has no date'
    days = (datetime.date.fromisoformat(mail.date) - prepared).days
    if days < 0:
        return f'the mail ({mail.date}) is dated before the ad was prepared ({prepared})'
    if days > PREPARED_MAX_DAYS:
        return (f'the ad was prepared {prepared}, {days} days before the mail: more than '
                f'{PREPARED_MAX_DAYS} days, so the prepared form may never have been sent')
    return None


def _relay_reason(mail, rows):
    """Why this mail is not the employer's own confirmation (a forward, an agency or job board), or None."""
    text = f'{mail.subject}\n{mail.body}'
    if FORWARDED_RE.search(text):
        return "a forwarded mail, not the company's own confirmation"
    if _domain_companies(mail.sender_addr, {r['company']: _aliases(r['company']) for r in rows}):
        return None
    domain = mail.sender_addr.rpartition('@')[2].split('.')
    names = {_loose(w) for w in re.findall(r'\w+', mail.sender_name)} | {_loose(mail.sender_name)}
    if len(domain) >= 2:
        names.add(_loose(domain[-2]))
    if names & AGENCY_NAMES or AGENCY_RE.search(text):
        return "an agency or job board mail, not from the company's own domain"
    return None


def _source(mail):
    return f'email:{mail.message_id}' if mail.message_id else f'email:{mail.sender_addr}:{mail.date}'


APPLIED_ON_RE = re.compile(r'(?:Submitted by candidate|Applied) (\d{4}-\d{2}-\d{2})')


def _claim_applied_row(mail, rows, claimed):
    """An APPLIED row among an ambiguous match, applied within a day of the mail and not yet claimed by
    another confirmation. Two mails for one recorded application leave the second as a proposal."""
    if not mail.date:
        return None
    day = datetime.date.fromisoformat(mail.date)
    for r in rows:
        if r['decision'] != 'APPLIED' or r['url'] in claimed:
            continue
        dates = APPLIED_ON_RE.findall(r['reason_or_open_unknown'])
        if any(abs((datetime.date.fromisoformat(d) - day).days) <= 1 for d in dates):
            claimed.add(r['url'])
            return r
    return None


REJECTABLE = ('applied', 'interview', 'no-response')


def _rejection(mail, m, root, dry_run):
    """Record a rejection of the one applied row it names; anything doubtful stays a proposal."""
    if m.rows and all(r['status'] == 'rejected (company)' for r in m.rows):
        return Outcome(mail, REJECTION, 'already-rejected', m)
    relay = _relay_reason(mail, m.rows)
    if relay:
        return Outcome(mail, REJECTION, 'rejection', m._replace(why=f'{m.why}; {relay}'))
    if m.verdict != 'exact':
        return Outcome(mail, REJECTION, 'rejection', m)
    row = m.rows[0]
    if row['status'] not in REJECTABLE:
        return Outcome(mail, REJECTION, 'rejection', m._replace(why=f"{m.why}, but the row is {row['status']}"))
    applied = APPLIED_ON_RE.findall(row['reason_or_open_unknown'])
    if mail.date and applied and max(applied) > mail.date:
        return Outcome(mail, REJECTION, 'rejection', m._replace(
            why=f'{m.why}, but the mail ({mail.date}) is older than the application ({max(applied)})'))
    if dry_run:
        return Outcome(mail, REJECTION, 'would-reject', m)
    try:
        jobs.set_status(row['url'], 'rejected (company)', note=_status_note('rejected (company)', mail.date),
                        source=_source(mail), date=mail.date, root=root)
    except jobs.JobsError as e:
        return Outcome(mail, REJECTION, 'rejection', m._replace(why=f'set-status refused: {e}'))
    return Outcome(mail, REJECTION, 'rejected', m)


def process(mails, root=jobs.ROOT, dry_run=False):
    """Classify and match each mail (oldest first, one per Message-ID); record exact confirmations
    and clear rejections."""
    seen, outcomes = set(), []
    claimed = set()  # APPLIED rows a confirmation mail already accounts for
    ambiguous = []  # proposals settled after every exact match has claimed its row
    ads = jobs.load_ads(root)
    for mail in sorted(mails, key=lambda m: (m.date or '', m.message_id)):
        key = mail.message_id or (mail.sender_addr, mail.subject, mail.date)
        if key in seen:
            continue
        seen.add(key)
        kind = classify(mail)
        if kind == OTHER:
            outcomes.append(Outcome(mail, kind, 'ignored'))
            continue
        m = match(mail, ads)
        if kind == REJECTION:
            outcomes.append(_rejection(mail, m, root, dry_run))
            if outcomes[-1].group == 'rejected':
                ads = jobs.load_ads(root)
            continue
        if kind != CONFIRMATION:
            outcomes.append(Outcome(mail, kind, kind, m))
            continue
        relay = _relay_reason(mail, m.rows)
        if relay:
            outcomes.append(Outcome(mail, kind, 'proposal', m._replace(why=f'{m.why}; {relay}')))
            continue
        if m.verdict != 'exact':
            outcomes.append(Outcome(mail, kind, 'proposal', m))
            ambiguous.append(len(outcomes) - 1)
            continue
        row = m.rows[0]
        blocker = None if row['decision'] == 'APPLIED' else _record_blocker(row, root, mail)
        if row['decision'] == 'APPLIED':
            claimed.add(row['url'])
            outcomes.append(Outcome(mail, kind, 'already', m))
        elif blocker:
            outcomes.append(Outcome(mail, kind, 'proposal', m._replace(why=f'{m.why}, but {blocker}')))
        elif dry_run:
            claimed.add(row['url'])
            outcomes.append(Outcome(mail, kind, 'would-record', m))
        else:
            try:
                notes = jobs.record_applied(row['url'], date=mail.date, source=_source(mail), root=root)
            except jobs.JobsError as e:
                outcomes.append(Outcome(mail, kind, 'proposal', m._replace(why=f'record-applied refused: {e}')))
                continue
            claimed.add(row['url'])
            changed = any(not n.startswith('warning') for n in notes)
            outcomes.append(Outcome(mail, kind, 'recorded' if changed else 'already', m, notes))
            ads = jobs.load_ads(root)
    for i in ambiguous:
        o = outcomes[i]
        row = _claim_applied_row(o.mail, o.match.rows, claimed)
        if row:
            outcomes[i] = replace(o, group='already', match=o.match._replace(
                rows=[row], why=f'{o.match.why}; one of them was applied within a day of the mail'))
    return outcomes


# ---------------------------------------------------------------- report

def _row_line(r):
    return f"{r['company']} · {r['role']} · {r['status']}"


def _mail_line(m):
    who = f'{m.sender_name} <{m.sender_addr}>' if m.sender_name else m.sender_addr
    return f'{m.date or "????-??-??"}  "{m.subject}" · {who}'


def _status_note(status, day):
    return f"{'Rejection' if status == 'rejected (company)' else 'Interview invite'} email {day or ''}".strip()


def _set_status_args(mail, url, status):
    return (['set-status', url, status, '--note', _status_note(status, mail.date), '--source', _source(mail)]
            + (['--date', mail.date] if mail.date else []))


def _commands(o, root):
    day, src = o.mail.date, _source(o.mail)
    lines = []
    if o.group == 'incomplete':
        lines.append('      a reminder for an unsent application: record only if the candidate says it was submitted')
    for r in o.match.rows[:8]:
        if o.group in ('proposal', 'incomplete'):
            args = ['record-applied', r['url'], '--source', src] + (['--date', day] if day else [])
        else:
            status = 'rejected (company)' if o.group == 'rejection' else 'interview'
            if r['status'] == status:
                lines.append(f'      already {status}: {_row_line(r)}')
                continue
            args = _set_status_args(o.mail, r['url'], status)
        lines.append(f'      {_row_line(r)}\n        {jobs.cli_command(args, root)}')
    if len(o.match.rows) > 8:
        lines.append(f'      … {len(o.match.rows) - 8} more rows')
    if not o.match.rows and o.group == 'proposal':
        lines.append(f"      not tracked: find it with {jobs.cli_command(['seen', '<company or ad URL>'], root)}, "
                     f"add it with jobs.py add, then run record-applied")
    return lines


GROUPS = [('recorded', 'Recorded'), ('would-record', 'Would record (dry run)'), ('already', 'Already applied'),
          ('rejected', 'Rejections recorded'), ('would-reject', 'Would record rejections (dry run)'),
          ('already-rejected', 'Rejections already recorded'),
          ('proposal', "Proposals: confirmations to record only after the candidate confirms"),
          ('incomplete', 'Unfinished applications'),
          ('rejection', 'Possible rejections'), ('interview', 'Possible interviews')]


def render(outcomes, root=jobs.ROOT, header=''):
    out = [header] if header else []
    for group, title in GROUPS:
        items = [o for o in outcomes if o.group == group]
        if not items:
            continue
        out.append(f'{title} ({len(items)})')
        for o in items:
            if group in ('recorded', 'would-record', 'already', 'rejected', 'would-reject', 'already-rejected'):
                r = o.match.rows[0]
                to = ' → rejected (company)' if group in ('rejected', 'would-reject') else ''
                out.append(f"  {o.mail.date}  {_row_line(r)}{to}  ← \"{o.mail.subject}\"")
                if group == 'recorded':
                    out.append('      ' + '; '.join(o.notes))
                elif group == 'would-record':
                    args = ['record-applied', r['url'], '--source', _source(o.mail)]
                    dated = args + (['--date', o.mail.date] if o.mail.date else [])
                    out.append('      ' + jobs.cli_command(dated, root))
                elif group == 'would-reject':
                    rejected = _set_status_args(o.mail, r['url'], 'rejected (company)')
                    out.append('      ' + jobs.cli_command(rejected, root))
            else:
                out.append(f'  {_mail_line(o.mail)}')
                out.append(f'      {o.match.verdict}: {o.match.why}')
                out += _commands(o, root)
    ignored = sum(o.group == 'ignored' for o in outcomes)
    out.append(f'Ignored: {ignored} mail{"s" if ignored != 1 else ""} not about an application')
    return '\n'.join(out)


# ---------------------------------------------------------------- IO

def read_eml_dir(path):
    names = sorted(n for n in os.listdir(path) if n.lower().endswith('.eml'))
    for n in names:
        with open(os.path.join(path, n), 'rb') as f:
            yield f.read()


def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise MailError(f'cannot run {cmd[0]} ({e.__class__.__name__}).\n{SETUP_HELP}')


def _keychain(user):
    find = ['security', 'find-generic-password', '-s', KEYCHAIN_SERVICE] + (['-a', user] if user else [])
    item = _run(find)
    if item.returncode != 0:
        raise MailError(SETUP_HELP)
    acct = re.search(r'"acct"<blob>="([^"]*)"', item.stdout)
    user = user or (acct.group(1) if acct else '')
    if not user:
        raise MailError(f'the Keychain item has no account; set {USER_ENV} or [mail] user, '
                        'or re-add it with -a <gmail address>')
    pw = _run(find + ['-w'])
    return user, pw.stdout.rstrip('\n') if pw.returncode == 0 else ''


def _secret_tool(user):
    pw = _run(['secret-tool', 'lookup', 'service', KEYCHAIN_SERVICE] + (['account', user] if user else []))
    return user, pw.stdout.rstrip('\n') if pw.returncode == 0 else ''


def credentials(root=jobs.ROOT):
    """(user, password) from the [mail] store in config.toml: keychain (default), secret-tool or env.
    The password is never printed or stored."""
    store = jobs.setting(root, 'mail', 'store', 'keychain') or 'keychain'
    user = os.environ.get(USER_ENV) or jobs.setting(root, 'mail', 'user', '')
    if store == 'keychain':
        user, pw = _keychain(user)
    elif store == 'secret-tool':
        user, pw = _secret_tool(user)
    elif store == 'env':
        pw = os.environ.get(PASSWORD_ENV, '')
    else:
        raise MailError(f'unknown [mail] store {store!r} in config.toml; one of keychain, secret-tool, env')
    if not pw.strip():
        raise MailError(SETUP_HELP)
    if not user:
        raise MailError(f'no Gmail address: set [mail] user in config.toml or {USER_ENV}')
    return user, pw


def _imap_quote(s):
    return '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _all_mail(conn):
    """The mailbox flagged \\All (its name is localized), else INBOX."""
    typ, data = conn.list()
    for line in data if typ == 'OK' else []:
        m = re.match(rb'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$', line or b'')
        if m and b'\\All' in m.group('flags').split():
            return m.group('name').decode('ascii', 'replace')
    return 'INBOX'


def fetch_imap(since, mailbox=None, root=jobs.ROOT):
    """Raw messages from Gmail newer than `since` matching GMAIL_QUERY. Read-only: BODY.PEEK, no flags change."""
    user, password = credentials(root)
    try:
        conn = imaplib.IMAP4_SSL(IMAP_HOST, timeout=60)
        try:
            conn.login(user, password)
            box = _imap_quote(mailbox) if mailbox else _all_mail(conn)
            typ, data = conn.select(box, readonly=True)
            if typ != 'OK':
                raise MailError(f'cannot open mailbox {box}: {data}')
            query = f'after:{since.replace("-", "/")} {GMAIL_QUERY}'
            typ, data = conn.uid('SEARCH', 'X-GM-RAW', _imap_quote(query))
            if typ != 'OK':
                raise MailError(f'Gmail search failed: {data}')
            uids = data[0].split()
            raws = []
            for i in range(0, len(uids), 50):
                typ, data = conn.uid('FETCH', b','.join(uids[i:i + 50]).decode(), '(BODY.PEEK[])')
                raws += [item[1] for item in data if isinstance(item, tuple)]
            return raws
        finally:
            try:
                conn.logout()
            except (imaplib.IMAP4.error, OSError):
                pass
    except imaplib.IMAP4.error as e:
        raise MailError(f'IMAP error for {user}: {e}. Check the stored app password.')
    except OSError as e:
        raise MailError(f'cannot reach {IMAP_HOST}: {e}')


def main(argv=None):
    ap = argparse.ArgumentParser(prog='mail_confirmations.py', description=__doc__.split('\n')[0])
    ap.add_argument('--since', help='YYYY-MM-DD (default: 30 days ago; eml-dir: no date filter)')
    ap.add_argument('--dry-run', action='store_true', help='report only, write nothing')
    ap.add_argument('--mailbox', help='IMAP mailbox (default: the \\All mailbox, "[Gmail]/All Mail")')
    ap.add_argument('--root', default=jobs.ROOT, help='workspace root (default: workspace/ in this repo)')
    ap.add_argument('--eml-dir', help='read .eml files from DIR instead of Gmail (no credentials needed)')
    a = ap.parse_args(argv)
    root = os.path.abspath(a.root)
    if a.since:
        try:
            datetime.date.fromisoformat(a.since)
        except ValueError:
            ap.error(f'--since {a.since!r}: want YYYY-MM-DD')
    try:
        if a.eml_dir:
            raws, where = list(read_eml_dir(a.eml_dir)), f'eml-dir {a.eml_dir}'
        else:
            since = a.since or (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
            raws, where = fetch_imap(since, a.mailbox, root), f'Gmail since {since}'
    except MailError as e:
        print(f'error: {e}', file=sys.stderr)
        return 2
    mails = [parse(r) for r in raws]
    if a.since:
        mails = [m for m in mails if (m.date or '') >= a.since]
    outcomes = process(mails, root, a.dry_run)
    header = f'Mail confirmations · {len(mails)} mails · {where}' + (' · dry run' if a.dry_run else '')
    print(render(outcomes, root, header))
    return 0


if __name__ == '__main__':
    sys.exit(main())
