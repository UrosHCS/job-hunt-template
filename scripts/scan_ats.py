"""Find new, pre-filtered job leads on the tracked companies' public ATS boards. No LLM, stdlib only.

    python3 scripts/scan_ats.py detect            # build/extend pipeline/ats-boards.csv
    python3 scripts/scan_ats.py scan              # write pipeline/scans/<date>.csv
    python3 scripts/scan_ats.py watch             # scan, then notify about leads not seen or announced before
    options: --root DIR  --limit N  --all (include Rejected companies)
             --no-ts-filter (scan: only when the candidate turns the language gate off)

The filter rules are the [scan] table of the workspace's config.toml.
Leads still need screening against the gates in strategy.md. Never writes the ad index (pipeline/ads/).
"""
import argparse
import collections
import concurrent.futures
import csv
import dataclasses
import datetime
import glob
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import jobs

USER_AGENT = "job-board-scanner/1.0"
TIMEOUT = 20
WORKERS = 8
# Workable rate limits slug guessing and no guessed Workable board had postings, so it is URL-only.
NO_PROBE = {"workable"}
MIN_INTERVAL = {"apply.workable.com": 3.0}  # seconds between requests; Workable answers bursts with 429
BOARD_FIELDS = ["company", "ats", "slug", "last_scanned"]
LEAD_FIELDS = ["company", "role", "url", "location", "pay", "source_api", "posted_at"]


@dataclasses.dataclass
class Posting:
    title: str
    url: str
    locations: list
    workplace: str = ""  # "remote", "hybrid", "onsite" or "" when the ATS does not say
    pay: str = ""
    posted_at: str = ""
    text: str = ""


# --- ATS adapters ---

def _ashby(data):
    for j in data["jobs"]:
        if not j.get("isListed", True):
            continue
        yield Posting(
            title=j["title"],
            url=j["jobUrl"],
            locations=[j.get("location") or ""] + [s.get("location") or "" for s in j.get("secondaryLocations") or []],
            workplace=(j.get("workplaceType") or "").lower(),
            pay=(j.get("compensation") or {}).get("compensationTierSummary") or "",
            posted_at=(j.get("publishedAt") or "")[:10],
            text=j.get("descriptionPlain") or "",
        )


def _greenhouse(data):
    for j in data["jobs"]:
        yield Posting(
            title=j["title"],
            url=j["absolute_url"],
            locations=re.split(r"\s*[;|]\s*", (j.get("location") or {}).get("name") or ""),
            posted_at=(j.get("first_published") or j.get("updated_at") or "")[:10],
            text=html.unescape(j.get("content") or ""),
        )


def _lever(data):
    for j in data:
        cats = j.get("categories") or {}
        pay = j.get("salaryRange") or {}
        created = j.get("createdAt")
        lists = " ".join(f"{x.get('text', '')} {x.get('content', '')}" for x in j.get("lists") or [])
        yield Posting(
            title=j["text"],
            url=j["hostedUrl"],
            locations=cats.get("allLocations") or [cats.get("location") or ""],
            workplace=(j.get("workplaceType") or "").lower().replace("unspecified", ""),
            pay=f"{pay.get('currency', '')} {pay['min']}-{pay['max']} {pay.get('interval', '')}".strip() if pay.get("min") else "",
            posted_at=datetime.datetime.fromtimestamp(created / 1000, datetime.timezone.utc).date().isoformat() if created else "",
            text=" ".join([j.get("descriptionPlain") or "", lists, j.get("additionalPlain") or ""]),
        )


def _workable(data):
    for j in data["jobs"]:
        places = [", ".join(x for x in (p.get("city"), p.get("country")) if x) for p in j.get("locations") or []]
        yield Posting(
            title=j["title"],
            url=j["url"],
            locations=places or [", ".join(x for x in (j.get("city"), j.get("country")) if x)],
            workplace="remote" if j.get("telecommuting") else "",
            posted_at=j.get("published_on") or "",
            text=j.get("description") or "",
        )


@dataclasses.dataclass(frozen=True)
class Ats:
    careers: str  # regex over a careers or ad URL; group 1 is the slug
    api: str
    parse: object
    name_url: str  # where the board states its company name


ATS = {
    "ashby": Ats(r"jobs\.ashbyhq\.com/([^/?#]+)",
                 "https://api.ashbyhq.com/posting-api/job-board/{}?includeCompensation=true", _ashby,
                 "https://jobs.ashbyhq.com/{}"),
    "greenhouse": Ats(r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_(?:board|app)\?(?:[^#]*&)?for=)?(?!embed\b)([^/?#&]+)",
                      "https://boards-api.greenhouse.io/v1/boards/{}/jobs?content=true", _greenhouse,
                      "https://boards-api.greenhouse.io/v1/boards/{}"),
    "lever": Ats(r"jobs\.lever\.co/([^/?#]+)",
                 "https://api.lever.co/v0/postings/{}?mode=json", _lever,
                 "https://jobs.lever.co/{}"),
    "lever-eu": Ats(r"jobs\.eu\.lever\.co/([^/?#]+)",
                    "https://api.eu.lever.co/v0/postings/{}?mode=json", _lever,
                    "https://jobs.eu.lever.co/{}"),
    "workable": Ats(r"apply\.workable\.com/(?!j/|api/)([^/?#]+)",
                    "https://apply.workable.com/api/v1/widget/accounts/{}?details=true", _workable,
                    "https://apply.workable.com/api/v1/widget/accounts/{}"),
}


def parse_board_url(url):
    """(ats, slug) for a careers or ad URL on a supported ATS, else None."""
    for name, ats in ATS.items():
        m = re.search(r"^https?://" + ats.careers, url.strip(), re.I)
        if m:
            return name, m.group(1)
    return None


_host_locks = {host: threading.Lock() for host in MIN_INTERVAL}
_throttled = set()  # hosts that answered 429 twice; skipped for the rest of the run


def _pace(host):
    if host in MIN_INTERVAL:
        with _host_locks[host]:
            time.sleep(MIN_INTERVAL[host])


def fetch(url):
    """GET with one retry on transient errors."""
    host = urllib.parse.urlsplit(url).netloc
    if host in _throttled:
        raise OSError(f"{host} is rate limiting; skipped")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in (1, 2):
        _pace(host)
        delay = 2
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if attempt == 2 or (e.code < 500 and e.code != 429):
                if e.code == 429:
                    _throttled.add(host)
                raise
            if e.code == 429:
                delay = 30
        except (OSError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(delay)


def fetch_postings(ats, slug, get=fetch):
    return list(ATS[ats].parse(json.loads(get(ATS[ats].api.format(slug)))))


# --- Files ---

def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_csv(path, fields, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fields, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def pipeline(root, *parts):
    return os.path.join(root, "pipeline", *parts)


def key_name(text):
    return " ".join(re.findall(r"[a-z0-9+#]+", text.lower()))


def tracked_companies(root, include_rejected):
    return [r for r in read_csv(pipeline(root, "companies.csv"))
            if include_rejected or r["status"] != "Rejected"]


# --- detect ---

def slug_candidates(company):
    """Likely board slugs: "Quill / Inkwell" -> quill, inkwell; "Hook.dev" -> hookdev, hook-dev."""
    out = []
    for part in re.sub(r"\([^)]*\)", "", company).split("/"):
        words = re.findall(r"[a-z0-9]+", part.lower())
        out += ["".join(words), "-".join(words)]
    return [s for s in dict.fromkeys(out) if s]


def names_match(company, board_name):
    def words(s):
        s = re.sub(r"\([^)]*\)", " ", s.lower())
        s = re.sub(r"\b(?:inc|ltd|llc|gmbh|careers|jobs|job board)\b", " ", s)
        return re.findall(r"[a-z0-9]+", s)

    b = "".join(words(board_name))
    for part in company.split("/"):
        a = words(part)
        # Equal ignoring spacing, or the board adds words after the full company name ("Acme Labs").
        if a and b and ("".join(a) == b or words(board_name)[: len(a)] == a):
            return True
    return False


def board_name(ats, slug, get=fetch):
    body = get(ATS[ats].name_url.format(slug))
    if ats in ("greenhouse", "workable"):
        return json.loads(body).get("name") or ""
    m = re.search(r"<title>([^<]*)</title>", body)
    return html.unescape(m.group(1)) if m else ""


def probe(company, get=fetch):
    """(ats, slug, postings) for the best name-matching board, or None."""
    hits = []
    for slug in slug_candidates(company):
        for ats in ATS:
            if ats in NO_PROBE:
                continue
            try:
                count = len(fetch_postings(ats, slug, get))
                # an empty board is usually a dead account that happens to share the name
                if count and names_match(company, board_name(ats, slug, get)):
                    hits.append((count, ats, slug))
            except (OSError, ValueError, KeyError, TypeError):
                continue
    if not hits:
        return None
    count, ats, slug = max(hits, key=lambda h: h[0])  # companies that moved ATS leave empty boards behind
    return ats, slug, count


def detect(root, include_rejected=False, limit=None, get=fetch):
    """Add a board row per company that has none. Existing rows are never changed.

    To reject a wrong match, set the row's ats to "none": it is then neither scanned nor probed again.
    """
    path = pipeline(root, "ats-boards.csv")
    rows = read_csv(path)
    covered = {r["company"].lower() for r in rows}
    todo = [c for c in tracked_companies(root, include_rejected) if c["company"].lower() not in covered]
    ad_urls = collections.defaultdict(list)
    for ad in jobs.load_ads(root):
        ad_urls[ad["company"].lower()].append(ad["url"])

    found, to_probe, counts = {}, [], collections.Counter()
    for c in todo:
        name = c["company"]
        hit, source = parse_board_url(c["careers_url"]), "careers_url"
        if not hit:
            hit, source = next(filter(None, map(parse_board_url, ad_urls[name.lower()])), None), "ad url"
        if hit:
            found[name] = hit
            counts[source] += 1
        elif not re.search(r"client|recruit", name, re.I):
            to_probe.append(name)

    probed = []
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
        for name, hit in zip(to_probe[:limit], pool.map(lambda n: probe(n, get), to_probe[:limit])):
            if hit:
                found[name] = hit[:2]
                probed.append(f"{name} -> {hit[0]}/{hit[1]} ({hit[2]} postings)")
                counts["probe"] += 1

    rows += [{"company": c["company"], "ats": found[c["company"]][0], "slug": found[c["company"]][1], "last_scanned": ""}
             for c in todo if c["company"] in found]
    write_csv(path, BOARD_FIELDS, rows)
    print(f"detect: {len(rows)} boards ({len(found)} new: "
          f"{', '.join(f'{v} from {k}' for k, v in counts.items()) or 'none'}); "
          f"{len(todo) - len(found)} companies without a board")
    for line in probed:
        print("  probed:", line)


# --- filters ---

def load_rules(root):
    """The filter rules: the [scan] table of the workspace's config.toml, the one place to tune them."""
    return jobs.load_config(root)["scan"]


def _has(rules, rule, text):
    patterns = rules[rule]
    return any(re.search(p, text, re.I) for p in ([patterns] if isinstance(patterns, str) else patterns))


def title_in_scope(rules, title):
    if not _has(rules, "title_include", title) or _has(rules, "title_exclude", title):
        return False
    if ("title_other_language" in rules and _has(rules, "title_other_language", title)
            and not _has(rules, "title_ts_language", title)):
        return False
    return not _has(rules, "title_other_speciality", title) or _has(rules, "title_core", title)


def location_ok(rules, locations, workplace="", title=""):
    """Gate 2: the home location, an open region (location_open), or nothing that restricts it.
    Hybrid/office only at home."""
    text = " ".join(locations)
    if _has(rules, "location_home", f"{text} {title}"):
        return True
    if workplace in ("hybrid", "onsite") and not re.search(r"\bremote|\banywhere", text, re.I):
        return False
    if _has(rules, "title_region_open", title):
        return True
    kinds = set()
    for loc in locations:
        if _has(rules, "location_open", loc) and not _has(rules, "location_closed", loc):
            return True
        rest = re.sub(rules["location_noise"], " ", loc, flags=re.I)
        if re.search(r"[^\W\d_]", rest):
            kinds.add("place")
    return "place" not in kinds and not _has(rules, "title_region_closed", title)


def stack_ok(rules, posting):
    """The language gate. A config without `stack_other` has none: every language passes."""
    if "stack_other" not in rules:
        return True
    text = f"{posting.title} {posting.text}"
    return bool(re.search(rules["stack"], text)) or not re.search(rules["stack_other"], text)


# --- dedupe ---

def url_keys(url):
    """The URL plus the ATS posting id, so /application suffixes and ?gh_jid= company pages still match."""
    keys = {jobs.normalize_url(url)}
    for m in re.finditer(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", url, re.I):
        keys.add(m.group(0).lower())
    for m in re.finditer(r"(?:greenhouse\.io/[^/]+/jobs/|[?&]gh_jid=)(\d+)|apply\.workable\.com/(?:[^/]+/)?(?:j|jobs/view)/([0-9A-F]+)", url):
        keys.add(m.group(1) or m.group(2))
    return keys


POSTING_ONLY_VERDICTS = {"rejected (gate)", "skipped"}


def verdict_covers_every_posting_of_the_role(status):
    return status not in POSTING_ONLY_VERDICTS


class Known:
    """Ads already logged or ruled out, matched by URL, or by company + title when the verdict
    covers every posting of the role (LinkedIn copies, reposts)."""

    def __init__(self, ads):
        self.urls, self.roles = set(), set()
        for company, role, url, status in ads:
            self.urls |= url_keys(url)
            if verdict_covers_every_posting_of_the_role(status):
                self.roles.add((key_name(company), key_name(role)))

    def has(self, company, role, url):
        return bool(url_keys(url) & self.urls) or (key_name(company), key_name(role)) in self.roles


def not_applicable(root):
    path = pipeline(root, "not-applicable.md")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if line.startswith("|") and len(cells) >= 3 and cells[2].startswith("http"):
                yield cells[0], cells[1], cells[2]


# --- scan ---

def scan(root, include_rejected=False, limit=None, get=fetch, today=None, ts_filter=True):
    today = today or datetime.date.today().isoformat()
    rules = load_rules(root)
    boards_path = pipeline(root, "ats-boards.csv")
    rows = read_csv(boards_path)
    if not rows:
        sys.exit("no pipeline/ats-boards.csv: run `scan_ats.py detect` first")
    tracked = {c["company"].lower() for c in tracked_companies(root, include_rejected)}
    boards = {}  # one fetch per board, even when two companies share it
    for r in rows:
        if r["company"].lower() in tracked and r["ats"] in ATS:
            boards.setdefault((r["ats"], r["slug"].lower()), []).append(r)
    selected = list(boards.values())[:limit]

    def one(shared):
        try:
            return shared, fetch_postings(shared[0]["ats"], shared[0]["slug"], get), None
        except (OSError, ValueError, KeyError, TypeError) as e:
            return shared, [], f"{type(e).__name__}: {e}"

    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(one, selected))

    logged = Known((a["company"], a["role"], a["url"], a["status"]) for a in jobs.load_ads(root))
    ruled_out = Known((*row, "not-applicable (candidate)") for row in not_applicable(root))
    leads, failures, stats = {}, [], collections.Counter()
    for shared, postings, error in results:
        company = shared[0]["company"]
        if error:
            failures.append(f"{company} ({shared[0]['ats']}/{shared[0]['slug']}): {error}")
            continue
        for r in shared:
            r["last_scanned"] = today
        for p in postings:
            stats["seen"] += 1
            title = " ".join(p.title.split())
            if not title_in_scope(rules, title):
                stats["title"] += 1
            elif not location_ok(rules, p.locations, p.workplace, title):
                stats["location"] += 1
            elif ts_filter and not stack_ok(rules, p):
                stats["other language, no TypeScript"] += 1
            elif any(ruled_out.has(r["company"], title, p.url) for r in shared):
                stats["not applicable"] += 1
            elif any(logged.has(r["company"], title, p.url) for r in shared):
                stats["already logged"] += 1
            else:
                location = "; ".join(dict.fromkeys(x for x in p.locations if x))
                lead = leads.get((company, key_name(title)))
                if lead:  # same role posted once per location
                    lead["location"] = "; ".join(dict.fromkeys(filter(None, lead["location"].split("; ") + location.split("; "))))
                    stats["duplicate posting"] += 1
                else:
                    leads[(company, key_name(title))] = {
                        "company": company, "role": title, "url": p.url, "location": location,
                        "pay": p.pay, "source_api": shared[0]["ats"], "posted_at": p.posted_at}

    print(f"scan: {len(selected) - len(failures)}/{len(selected)} boards, {stats['seen']} postings, {len(leads)} kept")
    print("  dropped: " + (", ".join(f"{v} {k}" for k, v in stats.items() if k != "seen") or "none"))
    for line in failures:
        print("  failed:", line)
    if failures and len(failures) == len(selected):
        sys.exit("every board failed; nothing written")
    # A --limit run is partial, so it must not overwrite the day's full scan.
    out = pipeline(root, "scans", f"{today}{'.partial' if limit else ''}.csv")
    kept = sorted(leads.values(), key=lambda x: x["posted_at"], reverse=True)
    write_csv(out, LEAD_FIELDS, kept)
    write_csv(boards_path, BOARD_FIELDS, rows)
    print(f"  wrote {os.path.relpath(out, root)}")
    return kept


# --- watch ---

def new_leads(leads, earlier):
    """The leads whose URL (or ATS posting id) matches none of the earlier URLs."""
    seen = set()
    for url in earlier:
        seen |= url_keys(url)
    return [lead for lead in leads if not url_keys(lead["url"]) & seen]


def _applescript(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def notify(title, message):
    """A desktop notification: osascript on macOS, notify-send on Linux. Returns True when it was sent;
    otherwise says why on stderr, which the schedule writes to watch.log."""
    if sys.platform == "darwin" and shutil.which("osascript"):
        cmd = ["osascript", "-e", f"display notification {_applescript(message)} with title {_applescript(title)}"]
    elif sys.platform == "darwin":
        return _no_notification("osascript is not installed")
    elif not shutil.which("notify-send"):
        return _no_notification("notify-send is not installed (Debian and Ubuntu: apt install libnotify-bin)")
    elif not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return _no_notification("DBUS_SESSION_BUS_ADDRESS is not set, so notify-send can't reach the desktop; "
                                "set it in the crontab line (README, Scan watch)")
    else:
        cmd = ["notify-send", title, message]
    try:
        done = subprocess.run(cmd, check=False, timeout=30, capture_output=True, text=True)
    except (subprocess.TimeoutExpired, OSError) as e:
        return _no_notification(f"{cmd[0]} failed: {e}")
    if done.returncode != 0:
        return _no_notification(f"{cmd[0]} exited {done.returncode}: {done.stderr.strip()}")
    return True


def _no_notification(why):
    print(f"notification not sent: {why}", file=sys.stderr)
    return False


def watch(root, get=fetch, today=None, alert=notify):
    """Scan, print the leads no notification announced yet, and send one notification about them.
    scan() already drops ads tracked in pipeline/ads/.

    pipeline/scans/.notified.txt lists every lead URL already announced, one per line, append-only.
    A lead joins it only after the notification went out, so a failed one is retried on the next run.
    The scan files can't serve as that record: a board that fails drops its leads from the day's file,
    and watch writes the day's file before it notifies. When .notified.txt is missing, the first run
    fills it from the scan files, or, with no scan file either, from this scan without a notification."""
    notified_path = pipeline(root, "scans", ".notified.txt")
    first_run = False
    if not os.path.exists(notified_path):
        scans = sorted(glob.glob(pipeline(root, "scans", "*.csv")))
        _record_notified(notified_path, [row for path in scans for row in read_csv(path)])
        first_run = not scans
    with open(notified_path, encoding="utf-8") as f:
        earlier = [line.strip() for line in f if line.strip()]
    print(f"watch {datetime.datetime.now():%Y-%m-%d %H:%M}")
    fresh = new_leads(scan(root, get=get, today=today), earlier)
    if first_run:
        _record_notified(notified_path, fresh)
        print(f"  first run: recorded {len(fresh)} leads already on the boards without a notification")
        return []
    for lead in fresh:
        print(f"  new: {lead['company']} · {lead['role']} · {lead['url']}")
    if fresh:
        names = "; ".join(f"{lead['company']}: {lead['role']}" for lead in fresh[:3])
        more = f" and {len(fresh) - 3} more" if len(fresh) > 3 else ""
        if alert("Job hunt scan", f"{len(fresh)} new lead{'s' if len(fresh) > 1 else ''}: {names}{more}"):
            _record_notified(notified_path, fresh)
    return fresh


def _record_notified(path, leads):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.writelines(lead["url"] + "\n" for lead in leads)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["detect", "scan", "watch"])
    ap.add_argument("--root", default=jobs.ROOT)
    ap.add_argument("--limit", type=int, help="detect: probe at most N companies; scan: fetch at most N boards")
    ap.add_argument("--all", action="store_true", help="include Rejected companies")
    ap.add_argument("--no-ts-filter", action="store_true", help="scan: keep non-TypeScript ads (language gate off)")
    args = ap.parse_args(argv)
    if args.command == "detect":
        detect(args.root, args.all, args.limit)
    elif args.command == "watch":
        watch(args.root)
    else:
        scan(args.root, args.all, args.limit, ts_filter=not args.no_ts_filter)


if __name__ == "__main__":
    main()
