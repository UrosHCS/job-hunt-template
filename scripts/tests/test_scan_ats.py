import contextlib
import csv
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import jobs  # noqa: E402
import scan_ats as s  # noqa: E402

FIXTURE_WORKSPACE = os.path.join(HERE, "fixtures", "workspace")
TEMPLATE_CONFIG = os.path.join(os.path.dirname(os.path.dirname(HERE)), "templates", "config.toml")
RULES = s.load_rules(FIXTURE_WORKSPACE)


def fixture(name):
    with open(os.path.join(HERE, "fixtures", name), encoding="utf-8") as f:
        return f.read()


def fake_get(responses):
    """A fetcher that serves recorded bodies and 404s everything else. No network."""
    def get(url):
        if url in responses:
            return responses[url]
        raise urllib.error.URLError(f"404 {url}")
    return get


def api(ats, slug):
    return s.ATS[ats].api.format(slug)


def quiet(fn, *args, **kwargs):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        fn(*args, **kwargs)
    return out.getvalue()


class BoardUrls(unittest.TestCase):
    def test_careers_urls(self):
        cases = {
            "https://jobs.ashbyhq.com/postwell": ("ashby", "postwell"),
            "https://jobs.ashbyhq.com/moss/7426cb12-3881-9354-f6a7-732be944d426": ("ashby", "moss"),
            "https://jobs.ashbyhq.com/The-Bend/d9457005?utm_source=x": ("ashby", "The-Bend"),
            "https://job-boards.greenhouse.io/gitlab": ("greenhouse", "gitlab"),
            "https://job-boards.eu.greenhouse.io/ferro30/jobs/5268582675": ("greenhouse", "ferro30"),
            "https://boards.greenhouse.io/neo4j": ("greenhouse", "neo4j"),
            "https://boards.greenhouse.io/embed/job_board?for=acme": ("greenhouse", "acme"),
            "https://jobs.lever.co/metabase": ("lever", "metabase"),
            "https://jobs.eu.lever.co/acme/123": ("lever-eu", "acme"),
            "https://apply.workable.com/huggingface/": ("workable", "huggingface"),
            "https://apply.workable.com/supportyourapp/j/7CCC3485CC": ("workable", "supportyourapp"),
            "https://apply.workable.com/j/144116C9BB": None,  # short link carries no account
            "https://dial.com/jobs": None,
            "https://www.linkedin.com/jobs/view/1/": None,
            "": None,
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(s.parse_board_url(url), expected)


class Filters(unittest.TestCase):
    def test_titles(self):
        kept = [
            "Senior Backend Engineer", "Backend Engineer", "Staff Full-Stack Developer", "FullStack Engineer - Data Solutions",
            "Software Engineer, Trust & Safety", "Senior Product Engineer", "Principal Engineer", "Tech Lead (Node&React)",
            "Senior Staff Level Engineer", "Platform Engineer", "Member of Technical Staff", "AI Engineer",
            "Senior Backend Engineer (Go)", "Backend Engineer, Customer Platform", "Senior Software Engineer, Marketing Platform",
            "Backend Engineer, Auth & Security", "Node.js Developer", "Full-Stack Engineer (Python/TypeScript)",
        ]
        dropped = [
            "Account Executive", "Engineering Manager", "Product Manager, Observability", "Developer Advocate",
            "Junior Software Engineer", "Software Engineer Intern", "Mid/Senior Backend Engineer",
            "Senior Java Developer", "Senior Ruby on Rails Engineer", "C++ Software Engineer",
            "Solutions Engineer", "Customer Support Engineer", "Forward Deployed Engineer", "Senior Design Engineer",
            "Senior Frontend Engineer", "Senior Mobile Software Engineer", "Staff Site Reliability Engineer",
            "Senior Security Platform Engineer", "Security Engineer, Platform", "Senior ML Engineer",
            "Senior Data Engineer", "QA Engineer", "System Engineer (Compute Node)",
            "Field Technical Lead – Data Center Deployments", "Member of Technical Staff - Post-Training",
            "Senior Engineer, Database Reliability", "General Engineering Application",
        ]
        for title in kept:
            with self.subTest(title=title):
                self.assertTrue(s.title_in_scope(RULES, title))
        for title in dropped:
            with self.subTest(title=title):
                self.assertFalse(s.title_in_scope(RULES, title))

    def test_locations(self):
        # (locations, workplace, title, kept)
        cases = [
            (["Remote"], "remote", "", True),
            ([""], "", "", True),
            (["Remote, Europe"], "", "", True),
            (["EMEA"], "", "", True),
            (["Home based - Worldwide"], "", "", True),
            (["Anywhere in the World"], "", "", True),
            (["Zagreb"], "hybrid", "", True),
            (["Remote (UTC-3 to UTC+3)", "Madrid"], "", "", True),
            (["San Francisco", "Remote - Europe"], "remote", "", True),
            (["Germany", "Croatia", "Poland"], "", "", True),
            (["Remote - US"], "remote", "", False),
            (["Americas"], "remote", "", False),
            (["Remote Germany"], "", "", False),
            (["London, UK (Remote)"], "", "", False),
            (["Germany", "Portugal", "Spain"], "remote", "", False),
            (["Berlin"], "onsite", "", False),
            (["Europe"], "hybrid", "", False),
            (["Remote", "United States"], "remote", "", False),
            (["Remote anywhere in the US"], "remote", "", False),
            (["Remote"], "remote", "Backend Engineer (US only)", False),
            (["Remote"], "remote", "Research Engineer (Pacific Time)", False),
            (["Paris, France"], "remote", "Engineer - EMEA Remote", True),
        ]
        for locations, workplace, title, kept in cases:
            with self.subTest(locations=locations, workplace=workplace, title=title):
                self.assertEqual(s.location_ok(RULES, locations, workplace, title), kept)

    def test_stack(self):
        def ok(text):
            return s.stack_ok(RULES, s.Posting("Backend Engineer", "u", [], text=text))

        self.assertTrue(ok("We use TypeScript and Go."))
        self.assertTrue(ok("Own our APIs end to end."))  # no language named: unknown, screen it
        self.assertTrue(ok(""))
        self.assertFalse(ok("Strong Python and Go experience."))
        self.assertFalse(ok("You write Java and C++ services."))

    def test_no_language_rules_means_no_language_gate(self):
        rules = {k: v for k, v in RULES.items()
                 if k not in ("title_other_language", "title_ts_language", "stack", "stack_other")}
        self.assertTrue(s.stack_ok(rules, s.Posting("Backend Engineer", "u", [], text="Java and C++ services.")))
        self.assertTrue(s.title_in_scope(rules, "Senior Java Backend Engineer"))
        self.assertFalse(s.title_in_scope(RULES, "Senior Java Backend Engineer"))


class Config(unittest.TestCase):
    def test_template_has_every_rule_and_every_pattern_compiles(self):
        with tempfile.TemporaryDirectory() as root:
            shutil.copy(TEMPLATE_CONFIG, os.path.join(root, "config.toml"))
            template = s.jobs.load_config(root)
        self.assertEqual(set(template["scan"]), set(RULES))
        for value in [*template["scan"].values(), *(st["banned"] for st in template["sets"].values())]:
            for pattern in [value] if isinstance(value, str) else value:
                re.compile(pattern)
        self.assertTrue(s.title_in_scope(template["scan"], "Senior Backend Engineer"))
        self.assertTrue(s.location_ok(template["scan"], ["Lisbon"], "hybrid"))

    def test_missing_config_names_the_template(self):
        with tempfile.TemporaryDirectory() as root, self.assertRaises(FileNotFoundError) as ctx:
            s.load_rules(root)
        self.assertIn("templates/config.toml", str(ctx.exception))


class Parsers(unittest.TestCase):
    def parse(self, ats):
        return list(s.ATS[ats].parse(json.loads(fixture(f"{ats}.json"))))

    def test_ashby(self):
        p = [x for x in self.parse("ashby") if x.title == "Backend Engineer" and x.locations == ["Europe"]][0]
        self.assertEqual((p.url, p.workplace, p.posted_at),
                         ("https://jobs.ashbyhq.com/postwell/9280beb1-9bc4-4419-21a0-926a73984e8e", "remote", "2026-09-18"))
        self.assertIn("TypeScript", p.text)

    def test_greenhouse(self):
        p = self.parse("greenhouse")[0]
        self.assertEqual((p.title, p.locations, p.posted_at),
                         ("Senior Developer Experience Writer", ["London, UK (Remote)"], "2026-03-19"))
        self.assertIn('<div class="content-intro">', p.text)  # entity-escaped HTML is decoded

    def test_lever(self):
        p = self.parse("lever")[1]
        self.assertEqual((p.title, p.locations, p.workplace, p.posted_at),
                         ("CI Engineer", ["Global Remote"], "remote", "2026-04-21"))

    def test_workable(self):
        p = self.parse("workable")[0]
        self.assertEqual((p.url, p.locations, p.workplace, p.posted_at),
                         ("https://apply.workable.com/j/81B46579FE", ["Paris, France"], "remote", "2026-05-29"))


class Workspace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        os.makedirs(os.path.join(self.root, "pipeline", "ads"))
        shutil.copy(os.path.join(FIXTURE_WORKSPACE, "config.toml"), self.root)
        self.write("ads/open.csv", ",".join(jobs.AD_COLUMNS) + "\n")
        self.write("companies.csv", "company,category,status,current_roles,status_reason,company_notes,careers_url,last_checked\n")

    def path(self, name):
        return os.path.join(self.root, "pipeline", name)

    def write(self, name, text):
        with open(self.path(name), "w", encoding="utf-8", newline="") as f:
            f.write(text)

    def add_csv_rows(self, name, rows):
        with open(self.path(name), "a", encoding="utf-8", newline="") as f:
            csv.writer(f, lineterminator="\n").writerows(rows)

    def company(self, name, status="Watch", careers_url=""):
        self.add_csv_rows("companies.csv", [[name, "", status, "", "", "", careers_url, ""]])

    def ad(self, company, role, url, status="applied", decision="APPLIED"):
        self.add_csv_rows("ads/open.csv", [[company, role, url, status, decision, "", "", "", "", "", ""]])

    def read(self, name):
        with open(self.path(name), encoding="utf-8", newline="") as f:
            return f.read()


class Scan(Workspace):
    POSTWELL_EU = "https://jobs.ashbyhq.com/postwell/9280beb1-9bc4-4419-21a0-926a73984e8e"

    def setUp(self):
        super().setUp()
        self.company("Postwell")
        self.company("Ferro")
        self.write("ats-boards.csv", "company,ats,slug,last_scanned\nPostwell,ashby,postwell,\nFerro,greenhouse,ferro30,\n")
        self.get = fake_get({api("ashby", "postwell"): fixture("ashby.json"),
                             api("greenhouse", "ferro30"): fixture("greenhouse.json")})

    def scan(self, **kwargs):
        kwargs.setdefault("get", self.get)
        return quiet(s.scan, self.root, today="2030-01-02", **kwargs)

    def leads(self, name="scans/2030-01-02.csv"):
        return list(csv.DictReader(io.StringIO(self.read(name))))

    def test_writes_only_new_in_scope_leads(self):
        before = self.read("ads/open.csv")
        summary = self.scan()
        self.assertEqual(self.leads(), [{
            "company": "Postwell", "role": "Backend Engineer", "url": self.POSTWELL_EU, "location": "Europe",
            "pay": "", "source_api": "ashby", "posted_at": "2026-09-18"}])
        self.assertIn("2/2 boards, 7 postings, 1 kept", summary)
        self.assertEqual(self.read("ads/open.csv"), before)
        self.assertIn("Postwell,ashby,postwell,2030-01-02", self.read("ats-boards.csv"))

    def test_logged_url_is_dropped_even_with_application_suffix(self):
        self.ad("Someone else", "Other title", self.POSTWELL_EU + "/application?utm_source=x")
        self.scan()
        self.assertEqual(self.leads(), [])

    def test_logged_company_and_title_is_dropped_under_another_url(self):
        self.ad("postwell", "Backend  Engineer", "https://www.linkedin.com/jobs/view/1/")
        self.scan()
        self.assertEqual(self.leads(), [])

    def test_company_rejection_covers_the_title_under_another_url(self):
        self.ad("Postwell", "Backend Engineer", "https://www.linkedin.com/jobs/view/1/",
                status="rejected (company)", decision="DO NOT APPLY")
        self.scan()
        self.assertEqual(self.leads(), [])

    def test_gate_rejected_or_skipped_title_under_another_url_is_kept(self):
        for status in ("rejected (gate)", "skipped"):
            with self.subTest(status=status):
                self.write("ads/open.csv", ",".join(jobs.AD_COLUMNS) + "\n")
                self.ad("Postwell", "Backend Engineer", "https://www.linkedin.com/jobs/view/1/",
                        status=status, decision="DO NOT APPLY")
                self.scan()
                self.assertEqual([x["url"] for x in self.leads()], [self.POSTWELL_EU])

    def test_gate_rejected_posting_is_dropped_by_url(self):
        self.ad("Postwell", "Backend Engineer", self.POSTWELL_EU + "/application",
                status="rejected (gate)", decision="DO NOT APPLY")
        self.scan()
        self.assertEqual(self.leads(), [])

    def test_not_applicable_role_is_dropped(self):
        self.write("not-applicable.md",
                   "| Company | Role | URL | Reason | Date |\n|---|---|---|---|---|\n"
                   "| Postwell | Backend Engineer | https://old.example/1 | no | 2026-01-01 |\n")
        self.scan()
        self.assertEqual(self.leads(), [])

    def test_same_role_posted_per_location_becomes_one_lead(self):
        job = {"title": "Backend Engineer", "isRemote": True, "descriptionPlain": "TypeScript"}
        board = {"jobs": [dict(job, jobUrl="https://x/1", location="Europe"),
                          dict(job, jobUrl="https://x/2", location="EMEA")]}
        self.scan(get=fake_get({api("ashby", "postwell"): json.dumps(board),
                                api("greenhouse", "ferro30"): '{"jobs": []}'}))
        self.assertEqual([(x["url"], x["location"]) for x in self.leads()], [("https://x/1", "Europe; EMEA")])

    def test_greenhouse_id_matches_company_careers_page(self):
        board = {"jobs": [{"title": "Backend Engineer", "location": {"name": "Remote, EMEA"},
                           "absolute_url": "https://ferro.example/careers?gh_jid=5268582675"}]}
        self.ad("x", "y", "https://job-boards.eu.greenhouse.io/ferro30/jobs/5268582675")
        self.scan(get=fake_get({api("ashby", "postwell"): '{"jobs": []}',
                                api("greenhouse", "ferro30"): json.dumps(board)}))
        self.assertEqual(self.leads(), [])

    def test_a_failed_board_is_reported_and_not_dated(self):
        summary = self.scan(get=fake_get({api("ashby", "postwell"): fixture("ashby.json")}))
        self.assertIn("1/2 boards", summary)
        self.assertIn("failed: Ferro (greenhouse/ferro30)", summary)
        self.assertIn("Ferro,greenhouse,ferro30,\n", self.read("ats-boards.csv"))
        self.assertEqual(len(self.leads()), 1)

    def test_total_failure_does_not_overwrite_the_day_file(self):
        self.scan()
        good = self.read("scans/2030-01-02.csv")
        with self.assertRaises(SystemExit):
            self.scan(get=fake_get({}))
        self.assertEqual(self.read("scans/2030-01-02.csv"), good)

    def test_limited_run_writes_a_separate_file(self):
        self.scan(limit=1)
        self.assertEqual(len(self.leads("scans/2030-01-02.partial.csv")), 1)
        self.assertFalse(os.path.exists(self.path("scans/2030-01-02.csv")))


class Watch(Scan):
    FERRO_LEAD = "https://job-boards.greenhouse.io/ferro30/jobs/7001"

    def watch(self, get=None, sent=True):
        alerts = []

        def alert(title, message):
            alerts.append(message)
            return sent
        with contextlib.redirect_stdout(io.StringIO()):
            fresh = s.watch(self.root, get=get or self.get, today="2030-01-02", alert=alert)
        return [x["url"] for x in fresh], alerts

    def started(self):
        """A watch that already ran once on boards with no in-scope posting."""
        self.watch(get=fake_get({api("ashby", "postwell"): '{"jobs": []}',
                                 api("greenhouse", "ferro30"): '{"jobs": []}'}))

    def ferro_board(self):
        board = {"jobs": [{"title": "Backend Engineer", "location": {"name": "Remote, EMEA"},
                           "absolute_url": self.FERRO_LEAD, "content": "TypeScript"}]}
        return json.dumps(board)

    def test_first_run_records_the_boards_without_a_notification(self):
        self.assertEqual(self.watch(), ([], []))
        self.assertEqual(self.watch(), ([], []))
        self.assertIn(self.POSTWELL_EU, self.read("scans/.notified.txt"))

    def test_first_run_with_scan_history_notifies_what_the_history_lacks(self):
        os.makedirs(self.path("scans"))
        self.write("scans/2029-12-20.csv", "company,role,url,location,pay,source_api,posted_at\n")
        self.assertEqual(self.watch(), ([self.POSTWELL_EU], ["1 new lead: Postwell: Backend Engineer"]))

    def test_new_lead_is_announced_once(self):
        self.started()
        self.assertEqual(self.watch(), ([self.POSTWELL_EU], ["1 new lead: Postwell: Backend Engineer"]))
        self.assertEqual(self.watch(), ([], []))

    def test_board_that_fails_and_recovers_the_same_day_is_not_announced_again(self):
        self.started()
        with_ferro = {api("ashby", "postwell"): '{"jobs": []}', api("greenhouse", "ferro30"): self.ferro_board()}
        self.assertEqual(self.watch(get=fake_get(with_ferro)),
                         ([self.FERRO_LEAD], ["1 new lead: Ferro: Backend Engineer"]))
        ferro_down = {api("ashby", "postwell"): '{"jobs": []}'}
        self.assertEqual(self.watch(get=fake_get(ferro_down)), ([], []))
        self.assertNotIn(self.FERRO_LEAD, self.read("scans/2030-01-02.csv"))
        self.assertEqual(self.watch(get=fake_get(with_ferro)), ([], []))

    def test_failed_notification_is_retried_on_the_next_run(self):
        self.started()
        self.assertEqual(self.watch(sent=False), ([self.POSTWELL_EU], ["1 new lead: Postwell: Backend Engineer"]))
        self.assertEqual(self.watch(), ([self.POSTWELL_EU], ["1 new lead: Postwell: Backend Engineer"]))
        self.assertEqual(self.watch(), ([], []))

    def test_tracked_ad_is_not_new(self):
        self.started()
        self.ad("Postwell", "Backend Engineer", self.POSTWELL_EU, status="needs-decision", decision="OPEN")
        self.assertEqual(self.watch(), ([], []))

    def test_new_leads_matches_by_posting_id(self):
        earlier = ["https://boards.greenhouse.io/ferro30/jobs/5268582675"]
        leads = [{"url": "https://ferro.example/careers?gh_jid=5268582675"}, {"url": "https://x.example/2"}]
        self.assertEqual(s.new_leads(leads, earlier), [{"url": "https://x.example/2"}])


class Notify(unittest.TestCase):
    def notify(self, platform, which, env=None, run=None):
        err = io.StringIO()
        with mock.patch.object(s.sys, "platform", platform), \
                mock.patch.object(s.shutil, "which", lambda name: f"/usr/bin/{name}" if name in which else None), \
                mock.patch.dict(os.environ, env or {}, clear=True), \
                mock.patch.object(s.subprocess, "run", run or mock.Mock(side_effect=AssertionError("ran"))), \
                contextlib.redirect_stderr(err):
            return s.notify("title", "message"), err.getvalue()

    def test_linux_without_notify_send_or_a_session_bus_logs_why(self):
        self.assertEqual(self.notify("linux", []), (False, "notification not sent: notify-send is not installed "
                                                           "(Debian and Ubuntu: apt install libnotify-bin)\n"))
        sent, err = self.notify("linux", ["notify-send"])
        self.assertFalse(sent)
        self.assertIn("DBUS_SESSION_BUS_ADDRESS is not set", err)

    def test_a_timeout_or_a_failing_command_is_reported_not_raised(self):
        env = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"}
        timeout = mock.Mock(side_effect=s.subprocess.TimeoutExpired("notify-send", 30))
        sent, err = self.notify("linux", ["notify-send"], env, timeout)
        self.assertFalse(sent)
        self.assertIn("notify-send failed", err)
        failing = mock.Mock(return_value=s.subprocess.CompletedProcess([], 1, "", "no daemon"))
        self.assertEqual(self.notify("linux", ["notify-send"], env, failing),
                         (False, "notification not sent: notify-send exited 1: no daemon\n"))
        ok = mock.Mock(return_value=s.subprocess.CompletedProcess([], 0, "", ""))
        self.assertEqual(self.notify("darwin", ["osascript"], {}, ok), (True, ""))


class Detect(Workspace):
    def setUp(self):
        super().setUp()
        self.company("Direct", careers_url="https://jobs.lever.co/directco")
        self.company("FromAd", careers_url="https://fromad.example/careers")
        self.ad("FromAd", "Engineer", "https://jobs.ashbyhq.com/fromad-hq/abc")
        self.company("Hugging Face")
        self.company("Impostor")
        self.company("Hollow")
        self.company("Gone", status="Rejected", careers_url="https://jobs.ashbyhq.com/gone")
        jobs = fixture("greenhouse.json")
        self.get = fake_get({
            api("greenhouse", "huggingface"): jobs,
            s.ATS["greenhouse"].name_url.format("huggingface"): '{"name": "Hugging Face"}',
            api("greenhouse", "impostor"): jobs,
            s.ATS["greenhouse"].name_url.format("impostor"): '{"name": "Imposter Games"}',
            api("greenhouse", "hollow"): '{"jobs": []}',
            s.ATS["greenhouse"].name_url.format("hollow"): '{"name": "Hollow"}',
        })

    def boards(self):
        return [(r["company"], r["ats"], r["slug"]) for r in csv.DictReader(io.StringIO(self.read("ats-boards.csv")))]

    def test_url_hints_and_name_checked_probes(self):
        quiet(s.detect, self.root, get=self.get)
        self.assertEqual(self.boards(), [("Direct", "lever", "directco"), ("FromAd", "ashby", "fromad-hq"),
                                         ("Hugging Face", "greenhouse", "huggingface")])

    def test_all_includes_rejected(self):
        quiet(s.detect, self.root, include_rejected=True, get=self.get)
        self.assertIn(("Gone", "ashby", "gone"), self.boards())

    def test_rerun_keeps_edited_rows_and_adds_new_companies(self):
        self.write("ats-boards.csv", "company,ats,slug,last_scanned\nHugging Face,none,,\n")
        quiet(s.detect, self.root, get=self.get)
        first = self.read("ats-boards.csv")
        quiet(s.detect, self.root, get=self.get)
        self.assertEqual(self.read("ats-boards.csv"), first)
        self.assertEqual(self.boards()[0], ("Hugging Face", "none", ""))
        self.company("Later", careers_url="https://jobs.ashbyhq.com/later")
        quiet(s.detect, self.root, get=self.get)
        self.assertEqual(self.read("ats-boards.csv"), first + "Later,ashby,later,\n")


class RateLimit(unittest.TestCase):
    def test_a_host_that_keeps_answering_429_is_left_alone(self):
        url = api("workable", "acme")
        limited = urllib.error.HTTPError(url, 429, "Too Many Requests", None, None)
        s._throttled.clear()
        self.addCleanup(s._throttled.clear)
        with mock.patch("time.sleep"), mock.patch("urllib.request.urlopen", side_effect=limited) as urlopen:
            for _ in range(3):
                with self.assertRaises(OSError):
                    s.fetch(url)
        self.assertEqual(urlopen.call_count, 2)  # first try and its one retry


class NameMatch(unittest.TestCase):
    def test_board_names(self):
        for company, board in [("Ferro", "Ferro (UK)"), ("Hook.dev", "Hook.dev"), ("Lemon.io", "Lemon.io Jobs"),
                               ("Cursor / Anysphere", "Anysphere"), ("Acme", "Acme Labs"), ("Dagster Labs", "DagsterLabs")]:
            with self.subTest(company=company, board=board):
                self.assertTrue(s.names_match(company, board))
        for company, board in [("Neon", "Neonatal Care"), ("Acme Labs", "Acme"), ("Hex", ""), ("Lago", "Jobs")]:
            with self.subTest(company=company, board=board):
                self.assertFalse(s.names_match(company, board))


if __name__ == "__main__":
    unittest.main()
