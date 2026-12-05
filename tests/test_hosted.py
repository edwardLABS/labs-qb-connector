"""Hosted-mode test: PostgreSQL, encrypted tokens, Microsoft 365 sign-in headers and roles.
Run on its own: python tests/test_hosted.py   (needs: pip install pgserver, plus requirements.txt)
"""
import base64
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from cryptography.fernet import Fernet  # noqa: E402
from fake_intuit import FakeIntuit  # noqa: E402

fake = FakeIntuit()
FAKE = f"http://127.0.0.1:{fake.serve().server_address[1]}"


def start_postgres():
    """A throwaway PostgreSQL: pgserver if installed, else the system's PostgreSQL 16 binaries."""
    try:
        import pgserver
        return pgserver.get_server(tempfile.mkdtemp()).get_uri()
    except ImportError:
        pass
    import glob
    import shutil
    import socket
    bin_dir = sorted(glob.glob("/usr/lib/postgresql/*/bin"))[-1]
    data = tempfile.mkdtemp()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    run_as = ["runuser", "-u", "postgres", "--"] if os.geteuid() == 0 else []
    if run_as:
        shutil.chown(data, "postgres")
    subprocess.run(run_as + [f"{bin_dir}/initdb", "-D", data, "-U", "postgres", "--auth=trust"],
                   check=True, capture_output=True)
    subprocess.run(run_as + [f"{bin_dir}/pg_ctl", "-D", data, "-w", "-l", f"{data}/log",
                             "-o", f"-p {port} -k {data} -c listen_addresses=127.0.0.1", "start"],
                   check=True, capture_output=True)
    return f"postgresql://postgres@127.0.0.1:{port}/postgres"


PG_URI = start_postgres()
ENV = {
    "QB_SETTINGS_FILE": "/nonexistent", "QB_CLIENT_ID": "id", "QB_CLIENT_SECRET": "secret",
    "QB_ENVIRONMENT": "production", "QB_AUTH_MODE": "entra",
    "QB_DATABASE_URL": PG_URI, "QB_TOKEN_KEY": Fernet.generate_key().decode(),
    "QB_REDIRECT_URI": "https://labs-connector.example/callback",
    "QB_AUTH_URL": FAKE + "/authorize", "QB_TOKEN_URL": FAKE + "/token", "QB_API_BASE": FAKE,
    "QB_PAGE_SIZE": "2",
}
os.environ.update(ENV)

from connector import db  # noqa: E402
from run import serve  # noqa: E402

server = serve(port=0)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_address[1]}"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))


def as_user(email, *roles):
    """The headers Azure App Service adds after Microsoft 365 sign-in."""
    principal = {"auth_typ": "aad", "claims": [{"typ": "roles", "val": r} for r in roles]}
    return {"X-MS-CLIENT-PRINCIPAL-NAME": email,
            "X-MS-CLIENT-PRINCIPAL": base64.b64encode(json.dumps(principal).encode()).decode()}


TECH = as_user("tech@labunker.com")
MONICA = as_user("monica@labunker.com", "Approver")
ED = as_user("edward.chen@labunker.com", "Approver", "Admin")


def call(path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method="POST" if body is not None else "GET",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with opener.open(req) as r:
            raw = r.read()
            if r.headers.get_content_type() == "text/html":
                return r.status, raw.decode(), r.headers
            return r.status, json.loads(raw or b"null"), r.headers
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw), e.headers
        except ValueError:
            return e.code, raw.decode(), e.headers


def connect(company, realm, who):
    status, _, headers = call(f"/connect/{company}", headers=who)
    if status != 302:
        return status
    state = urllib.parse.parse_qs(urllib.parse.urlparse(headers["Location"]).query)["state"][0]
    assert "redirect_uri=https%3A%2F%2Flabs-connector.example%2Fcallback" in headers["Location"]
    return call(f"/callback?code=abc&state={state}&realmId={realm}", headers=who)[0]


class Hosted(unittest.TestCase):
    def test_everything_in_order(self):
        # the privacy policy and terms are public (Intuit's app listing links to them)
        for path in ("/privacy", "/terms"):
            status, body, headers = call(path)
            self.assertEqual(status, 200, path)
            self.assertIn("Los Angeles Bunker Surveyors", body if isinstance(body, str) else "")
        # nobody gets in without Microsoft 365 sign-in
        for path in ("/", "/api/status", "/api/customers", "/connect/labs"):
            self.assertEqual(call(path)[0], 401, path)
        self.assertEqual(call("/api/sync", {"actor": "Ed"})[0], 401)
        half = {"X-MS-CLIENT-PRINCIPAL-NAME": "someone@evil.example"}
        self.assertEqual(call("/api/status", headers=half)[0], 401)

        # only an Admin can connect QuickBooks
        self.assertEqual(connect("labs", "111", TECH), 403)
        self.assertEqual(connect("labs", "111", MONICA), 403)
        self.assertEqual(connect("labs", "111", ED), 302)
        self.assertEqual(connect("labs-sg", "222", ED), 302)

        # tokens are encrypted in the database, and still work
        stored = db.row("SELECT access_token, refresh_token FROM connections WHERE company='labs'")
        self.assertTrue(stored["access_token"].startswith("enc:"))
        self.assertTrue(stored["refresh_token"].startswith("enc:"))
        self.assertNotIn("at-", stored["access_token"])
        status, me, _ = call("/api/status", headers=TECH)
        self.assertEqual((me["user"], me["auth_mode"]), ({"name": "tech@labunker.com", "roles": []}, "entra"))
        self.assertEqual(me["files"][0]["qb_company_name"], "Sandbox LA Bunker Surveyors")

        # any signed-in user can sync, search and request
        status, result, _ = call("/api/sync", {}, TECH)
        self.assertEqual({r["company"]: r["customers"] for r in result}, {"labs": 3, "labs-sg": 2})
        names = [c["name"] for c in call("/api/customers", headers=TECH)[1]]
        self.assertEqual(names, ["Chevron Marine Products LLC", "Maersk Oil Trading Inc", "Vitol Asia Pte Ltd"])
        status, req, _ = call("/api/requests", {"company": "labs", "actor": "Somebody Else",
                                                "fields": {"display_name": "Vitol Asia Pte Ltd"}}, TECH)
        self.assertEqual(status, 201)
        self.assertEqual(req["requested_by"], "tech@labunker.com")   # typed name is ignored

        # only an Approver can approve, reject, edit or deactivate
        rid = req["id"]
        self.assertEqual(call(f"/api/requests/{rid}/approve", {}, TECH)[0], 403)
        self.assertEqual(call(f"/api/requests/{rid}/reject", {}, TECH)[0], 403)
        self.assertEqual(call("/api/customers/labs/1", {"fields": {"email": "a@b.c"}}, TECH)[0], 403)
        self.assertEqual(call("/api/customers/labs/1/active", {"active": False}, TECH)[0], 403)
        self.assertEqual(len(fake.realms["111"]["customers"]), 3)    # nothing was written
        status, done, _ = call(f"/api/requests/{rid}/approve", {"actor": "Fake Name"}, MONICA)
        self.assertEqual(status, 200, done)
        self.assertEqual(done["request"]["decided_by"], "monica@labunker.com")
        self.assertEqual(len(call("/api/customers?q=vitol", headers=TECH)[1][0]["files"]), 2)
        self.assertEqual(call("/api/customers/labs/1", {"fields": {"email": "ap@chevron.example"}}, MONICA)[0], 200)
        self.assertEqual(call("/api/customers/labs/1/active", {"active": False}, MONICA)[0], 200)
        self.assertEqual(call("/api/customers/labs/1/active", {"active": True}, MONICA)[0], 200)

        # token refresh round-trips through encryption
        fake.valid_tokens.clear()
        self.assertEqual(call("/api/sync", {"company": "labs"}, MONICA)[0], 200)

        # a QuickBooks error reaches the user and is kept in the log with Intuit's reference
        fake.add("111", {"DisplayName": "Hidden Co"})          # in QuickBooks, not yet synced
        status, req2, _ = call("/api/requests", {"company": "labs", "fields": {"display_name": "Hidden Co"}}, TECH)
        status, err, _ = call(f"/api/requests/{req2['id']}/approve", {}, MONICA)
        self.assertEqual(status, 400)
        self.assertIn("Hidden Co", err["error"])
        logged = [e for e in call("/api/log", headers=ED)[1] if e["action"] == "qb_error"]
        self.assertEqual((logged[0]["detail"]["code"], logged[0]["detail"]["intuit_tid"]), ("6240", "tid-test-123"))
        call(f"/api/requests/{req2['id']}/reject", {}, MONICA)

        # the log records the signed-in account, not anything typed
        actors = {e["action"]: e["actor"] for e in call("/api/log", headers=ED)[1]}
        self.assertEqual(actors["connected"], "edward.chen@labunker.com")
        self.assertEqual(actors["request_created"], "tech@labunker.com")
        self.assertEqual(actors["request_approved"], "monica@labunker.com")

        # Light/Dark choice is saved per signed-in person
        self.assertEqual(call("/api/status", headers=ED)[1]["theme"], "light")
        self.assertEqual(call("/api/me/theme", {"theme": "dark"}, ED)[:2], (200, {"theme": "dark"}))
        self.assertEqual(call("/api/status", headers=ED)[1]["theme"], "dark")
        self.assertEqual(call("/api/status", headers=MONICA)[1]["theme"], "light")
        self.assertEqual(call("/api/me/theme", {"theme": "light"}, ED)[0], 200)
        self.assertEqual(call("/api/status", headers=ED)[1]["theme"], "light")
        self.assertEqual(call("/api/me/theme", {"theme": "purple"}, ED)[0], 400)
        self.assertEqual(call("/api/status", headers=ED)[1]["version"][:2], "V1")

        # the job log's service identity reads the shared lists and nothing else
        def as_app(app_id, *roles):
            claims = [{"typ": "appid", "val": app_id}] + [{"typ": "roles", "val": r} for r in roles]
            return {"X-MS-CLIENT-PRINCIPAL": base64.b64encode(json.dumps({"claims": claims}).encode()).decode()}
        JOBLOG = as_app("joblog-app-id", "JobLog")
        self.assertEqual(call("/api/me/theme", {"theme": "dark"}, JOBLOG)[0], 403)
        # App Service may also send a principal name for an app token: it is still the job log app
        JOBLOG_NAMED = {**JOBLOG, "X-MS-CLIENT-PRINCIPAL-NAME": "903507fe-aa55-4f7f-9b79-04f24bafd632"}
        self.assertEqual(call("/api/register/requests?ids=1", headers=JOBLOG_NAMED)[0], 200)
        self.assertEqual(call("/api/status", headers=JOBLOG_NAMED)[0], 403)
        status, reg, _ = call("/api/register/customers", headers=JOBLOG)
        self.assertEqual(status, 200, reg)
        self.assertEqual([set(c) for c in reg], [{"id", "name", "active"}] * len(reg))
        self.assertTrue(all(c["active"] for c in reg))
        self.assertEqual([c["name"] for c in call("/api/register/customers?q=VITOL", headers=JOBLOG)[1]],
                         ["Vitol Asia Pte Ltd"])
        for path in ("/api/status", "/api/customers", "/api/log", "/connect/labs"):
            self.assertEqual(call(path, headers=JOBLOG)[0], 403, path)
        self.assertEqual(call("/api/sync", {}, JOBLOG)[0], 403)
        self.assertEqual(call("/api/register/customers", headers=as_app("other-app"))[0], 401)
        self.assertEqual(call("/api/register/customers", headers=as_app("x", "Admin"))[0], 401)
        self.assertEqual(call("/api/register/customers", headers=TECH)[0], 200)

        # the billing app: customers with their QuickBooks IDs per file, and a sync; nothing else
        BILLING = as_app("billing-app-id", "Billing")
        status, withfiles, _ = call("/api/register/customers?files=1&q=vitol", headers=BILLING)
        self.assertEqual(status, 200, withfiles)
        self.assertEqual(set(withfiles[0]["files"]), {"labs", "labs-sg"})
        self.assertEqual(set(withfiles[0]["files"]["labs"]), {"qb_id", "display_name", "active", "currency"})
        for c in call("/api/register/customers?files=1&inactive=1", headers=BILLING)[1]:   # matches the stored records
            stored = {r["company"]: r["qb_id"] for r in
                      db.rows("SELECT company, qb_id FROM qb_customers WHERE customer_id=?", (c["id"],))}
            self.assertEqual({k: v["qb_id"] for k, v in c["files"].items()}, stored, c["name"])
        self.assertEqual(call("/api/register/customers?files=1", headers=JOBLOG)[0], 403)
        self.assertEqual(call("/api/register/customers?files=1", headers=TECH)[0], 200)
        self.assertEqual(call("/api/register/similar?name=vitol", headers=BILLING)[0], 200)
        status, companies, _ = call("/api/register/companies", headers=BILLING)
        self.assertEqual((status, companies), (200, [{"company": "labs", "realm_id": "111"},
                                                     {"company": "labs-sg", "realm_id": "222"}]))
        self.assertEqual(call("/api/register/companies", headers=JOBLOG)[0], 403)
        self.assertEqual(call("/api/register/companies", headers=TECH)[0], 200)
        # QuickBooks Locations of labs-sg for the job log: active only, sorted, cached
        status, locs, _ = call("/api/register/locations?company=labs-sg", headers=JOBLOG)
        self.assertEqual((status, locs), (200, [{"id": "2", "name": "Korea"}, {"id": "1", "name": "Singapore"}]))
        before = fake.department_queries
        self.assertEqual(call("/api/register/locations", headers=BILLING)[1], locs)   # labs-sg is the default
        self.assertEqual(call("/api/register/locations", headers=TECH)[0], 200)
        self.assertEqual(fake.department_queries, before)
        self.assertEqual(call("/api/register/locations", headers=as_app("other-app"))[0], 401)
        self.assertEqual(call("/api/register/locations?company=nope", headers=JOBLOG)[0], 400)
        status, synced, _ = call("/api/sync", {"company": "labs"}, BILLING)
        self.assertEqual((status, synced[0]["company"]), (200, "labs"))
        self.assertEqual(call("/api/sync", {}, JOBLOG)[0], 403)
        self.assertEqual(call("/api/register/requests", {"company": "labs", "requested_by": "x",
                              "fields": {"display_name": "Q"}}, BILLING)[0], 403)
        for path in ("/api/status", "/api/customers", "/api/log", "/api/requests"):
            self.assertEqual(call(path, headers=BILLING)[0], 403, path)
        self.assertEqual(call("/api/customers/labs/1/active", {"active": False}, BILLING)[0], 403)
        status, sim, _ = call("/api/register/similar?name=vitol%20asia", headers=JOBLOG)
        self.assertEqual(status, 200, sim)
        self.assertEqual([(s["name"], set(s)) for s in sim],
                         [("Vitol Asia Pte Ltd", {"id", "name", "active", "exact", "score"})])  # one entry, two files
        self.assertEqual(call("/api/register/similar?name=zz", headers=JOBLOG)[1], [])

        # the job log asks for new customers on its users' behalf; accounting decides
        reg_ids = {c["name"]: c["id"] for c in call("/api/register/customers", headers=JOBLOG)[1]}
        ask = lambda name, job=None: call("/api/register/requests", {
            "company": "labs", "requested_by": "op.wilmington", "job_ref": job,
            "fields": {"display_name": name}}, JOBLOG)
        status, dup, _ = ask("chevron marine products, llc")
        self.assertEqual((status, dup["code"], dup["register_id"]),
                         (409, "exists", reg_ids["Chevron Marine Products LLC"]))
        status, r1, _ = ask("Chevron Marine", "W26A001")
        self.assertEqual((status, r1["status"]), (201, "pending"))
        status, dup, _ = ask("CHEVRON MARINE")
        self.assertEqual((status, dup["code"], dup["request_id"]), (409, "pending", r1["request_id"]))
        r2 = ask("Shell Trading USA", "W26A002")[1]["request_id"]
        r3 = ask("Bogus Co")[1]["request_id"]
        self.assertEqual(call("/api/register/requests", {"company": "labs", "requested_by": "x",
                              "fields": {"display_name": "Y"}}, TECH)[0], 403)
        self.assertEqual(call(f"/api/requests/{r1['request_id']}/approve", {}, JOBLOG)[0], 403)
        pending = {r["id"]: r for r in call("/api/requests?status=pending", headers=MONICA)[1]}
        self.assertEqual(pending[r1["request_id"]]["job_ref"], "W26A001")

        chevron = reg_ids["Chevron Marine Products LLC"]
        self.assertEqual(call(f"/api/requests/{r1['request_id']}/use-existing", {"customer_id": chevron}, TECH)[0], 403)
        self.assertEqual(call(f"/api/requests/{r1['request_id']}/use-existing", {"customer_id": 99999}, MONICA)[0], 400)
        before = len(fake.realms["111"]["customers"])
        self.assertEqual(call(f"/api/requests/{r1['request_id']}/use-existing", {"customer_id": chevron}, MONICA)[0], 200)
        self.assertEqual(len(fake.realms["111"]["customers"]), before)          # nothing written to QuickBooks
        self.assertEqual(call(f"/api/requests/{r2}/approve", {}, MONICA)[0], 200)
        self.assertEqual(call(f"/api/requests/{r3}/reject", {"note": "Not a customer"}, MONICA)[0], 200)
        ids = f"{r1['request_id']},{r2},{r3},{rid},424242"
        status, states, _ = call(f"/api/register/requests?ids={ids}", headers=JOBLOG)
        self.assertEqual(status, 200, states)
        s1, s2, s3, s_old, s_none = states
        self.assertEqual((s1["status"], s1["register_id"], s1["merged"], s1["job_ref"]),
                         ("approved", chevron, True, "W26A001"))
        shell = {c["name"]: c["id"] for c in call("/api/register/customers", headers=JOBLOG)[1]}["Shell Trading USA"]
        self.assertEqual((s2["status"], s2["register_id"], s2["merged"]), ("approved", shell, False))
        self.assertEqual((s3["status"], s3["note"], s3["register_id"]), ("rejected", "Not a customer", None))
        self.assertEqual((s_old["status"], s_old["register_id"] is not None), ("approved", True))
        self.assertEqual(s_none, {"request_id": 424242, "status": "not_found"})
        self.assertEqual(call("/api/register/requests?ids=", headers=JOBLOG)[0], 400)
        self.assertEqual(call("/api/register/requests?ids=a", headers=JOBLOG)[0], 400)
        self.assertEqual(call(f"/api/register/requests?ids={r2}", headers=TECH)[0], 403)
        log = call("/api/log", headers=ED)[1]
        made = next(e for e in log if e["action"] == "request_created" and e["detail"].get("job_ref") == "W26A001")
        self.assertEqual(made["actor"], "op.wilmington via job log (app:joblog-app-id)")
        self.assertTrue(any(e["action"] == "request_merged" for e in log))

        # other sites cannot post even with a signed-in browser
        self.assertEqual(call("/api/sync", {}, {**ED, "Origin": "https://evil.example"})[0], 403)

    def test_refuses_unsafe_settings(self):
        def start(**changes):
            env = {**os.environ, **ENV, **changes}
            return subprocess.run([sys.executable, "-c", "import app"], cwd=ROOT, env=env,
                                  capture_output=True, text=True)
        self.assertEqual(start().returncode, 0)
        for change, word in (({"QB_TOKEN_KEY": ""}, "TOKEN_KEY"), ({"QB_AUTH_MODE": "local"}, "AUTH_MODE"),
                             ({"QB_DATABASE_URL": ""}, "DATABASE_URL"),
                             ({"QB_REDIRECT_URI": "http://localhost:3000/callback"}, "REDIRECT_URI")):
            result = start(**change)
            self.assertNotEqual(result.returncode, 0, change)
            self.assertIn(word, result.stderr)


if __name__ == "__main__":
    unittest.main()
