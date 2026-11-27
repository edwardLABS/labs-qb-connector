"""End-to-end test against the fake Intuit server. Run: python -m unittest discover tests"""
import json
import os
import pathlib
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

from fake_intuit import FakeIntuit  # noqa: E402

fake = FakeIntuit()
fake_server = fake.serve()
FAKE = f"http://127.0.0.1:{fake_server.server_address[1]}"
tmp = tempfile.mkdtemp()
os.environ.update({
    "QB_SETTINGS_FILE": os.path.join(tmp, "none.txt"),
    "QB_CLIENT_ID": "id", "QB_CLIENT_SECRET": "secret",
    "QB_DB_PATH": os.path.join(tmp, "test.db"),
    "QB_AUTH_URL": FAKE + "/authorize", "QB_TOKEN_URL": FAKE + "/token", "QB_API_BASE": FAKE,
    "QB_PAGE_SIZE": "2",
    "QB_COMPANIES": "labs=LA Bunker Surveyors; labs-sg=LA Singapore Bunker Surveyors;labs-3=Third File",
})

from connector import config, db  # noqa: E402
from run import serve  # noqa: E402

server = serve(port=0)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_address[1]}"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))


def call(path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method="POST" if body is not None else "GET",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with opener.open(req) as r:
            return r.status, json.loads(r.read() or b"null"), r.headers
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw), e.headers
        except ValueError:
            return e.code, raw.decode(), e.headers


def connect(company, realm):
    status, _, headers = call(f"/connect/{company}")
    assert status == 302, status
    state = urllib.parse.parse_qs(urllib.parse.urlparse(headers["Location"]).query)["state"][0]
    return call(f"/callback?code=abc&state={state}&realmId={realm}")


class Flow(unittest.TestCase):
    def test_everything_in_order(self):
        # connect both files
        self.assertEqual(connect("labs", "111")[0], 302)
        status, body, _ = connect("labs-sg", "111")  # same company picked twice
        self.assertEqual(status, 400)
        self.assertIn("already connected", body)
        self.assertEqual(connect("labs-sg", "222")[0], 302)
        files = {f["company"]: f for f in call("/api/status")[1]["files"]}
        self.assertEqual(files["labs"]["qb_company_name"], "Sandbox LA Bunker Surveyors")
        self.assertEqual(files["labs-sg"]["qb_company_name"], "Sandbox LA Singapore Bunker Surveyors")

        # sync follows pages (page size 2, 3 customers in file 1) and includes inactive
        status, result, _ = call("/api/sync", {"actor": "Ed"})
        self.assertEqual(status, 200)
        self.assertEqual({r["company"]: r["customers"] for r in result}, {"labs": 3, "labs-sg": 2})
        self.assertEqual(files["labs"]["active_customers"], 0)
        files = {f["company"]: f for f in call("/api/status")[1]["files"]}
        self.assertEqual(files["labs"]["active_customers"], 2)

        # same name in both files becomes one register customer with two links
        maersk = call("/api/customers?q=maersk")[1]
        self.assertEqual(len(maersk), 1)
        self.assertEqual({f["company"] for f in maersk[0]["files"]}, {"labs", "labs-sg"})
        self.assertEqual(len(call("/api/customers")[1]), 3)            # inactive hidden
        self.assertEqual(len(call("/api/customers?inactive=1")[1]), 4)
        self.assertEqual(len(call("/api/register/customers")[1]), 3)
        self.assertEqual([c["company"] for c in call("/api/register/companies")[1]], list(config.COMPANIES))

        self.assertEqual(len(call("/api/register/customers?inactive=1")[1]), 4)
        self.assertEqual(len(call("/api/customers?company=labs-sg")[1]), 2)

        # syncing again does not duplicate anything
        call("/api/sync", {"actor": "Ed"})
        self.assertEqual(len(call("/api/customers?inactive=1")[1]), 4)

        # duplicate warnings
        names = [m["display_name"] for m in call("/api/similar?name=Chevron%20Marine")[1]]
        self.assertEqual(names, ["Chevron Marine Products LLC"])
        vitol = call("/api/similar?name=vitol%20asia")[1]
        self.assertEqual(vitol[0]["company"], "labs-sg")
        self.assertEqual(call("/api/similar?name=Zzz%20Unknown%20Shipping")[1], [])

        # requests: validation
        self.assertEqual(call("/api/requests", {"company": "labs", "fields": {}, "actor": "Tech"})[0], 400)
        self.assertEqual(call("/api/requests", {"company": "labs", "actor": "",
                                                "fields": {"display_name": "X Co"}})[0], 400)
        status, body, _ = call("/api/requests", {"company": "labs", "actor": "Tech",
                                                 "fields": {"display_name": "chevron marine products llc"}})
        self.assertEqual(status, 400)
        self.assertIn("already exists", body["error"])

        # request a customer that exists only in the Singapore file -> allowed for the LA file
        status, req, _ = call("/api/requests", {"company": "labs", "actor": "Tech", "fields": {
            "display_name": "Vitol Asia Pte Ltd", "email": "ap@vitol.example", "city": "Singapore",
            "country": "Singapore", "currency": "usd"}})
        self.assertEqual(status, 201)
        self.assertEqual(call("/api/requests", {"company": "labs", "actor": "Tech2",
                                                "fields": {"display_name": "VITOL ASIA PTE LTD"}})[0], 400)
        self.assertEqual(len(call("/api/requests?status=pending")[1]), 1)
        self.assertEqual(call(f"/api/requests/{req['id']}/approve", {"actor": ""})[0], 400)

        status, approved, _ = call(f"/api/requests/{req['id']}/approve", {"actor": "Accounting"})
        self.assertEqual(status, 200, approved)
        created = fake.realms["111"]["customers"][approved["request"]["qb_id"]]
        self.assertEqual(created["DisplayName"], "Vitol Asia Pte Ltd")
        self.assertEqual(created["PrimaryEmailAddr"], {"Address": "ap@vitol.example"})
        self.assertEqual(created["BillAddr"], {"City": "Singapore", "Country": "Singapore"})
        self.assertEqual(created["CurrencyRef"], {"value": "USD"})
        vitol = call("/api/customers?q=vitol")[1]
        self.assertEqual(len(vitol), 1)                                 # linked, not duplicated
        self.assertEqual(len(vitol[0]["files"]), 2)
        self.assertEqual(approved["customer_id"], vitol[0]["id"])
        self.assertEqual(call(f"/api/requests/{req['id']}/approve", {"actor": "Accounting"})[0], 400)

        # QuickBooks refuses a duplicate (e.g. a vendor with that name): request stays pending
        fake.add("222", {"DisplayName": "Hidden Vendor Name"})
        _, req2, _ = call("/api/requests", {"company": "labs-sg", "actor": "Tech",
                                            "fields": {"display_name": "Hidden Vendor Name"}})
        status, body, _ = call(f"/api/requests/{req2['id']}/approve", {"actor": "Accounting"})
        self.assertEqual(status, 400)
        self.assertIn("already has", body["error"])
        self.assertEqual(call("/api/requests?status=pending")[1][0]["id"], req2["id"])
        # accounting fixes the name while approving
        status, fixed, _ = call(f"/api/requests/{req2['id']}/approve",
                                {"actor": "Accounting", "fields": {"display_name": "Hidden Name Pte Ltd"}})
        self.assertEqual(status, 200)
        self.assertEqual(fixed["request"]["fields"]["display_name"], "Hidden Name Pte Ltd")

        # reject
        _, req3, _ = call("/api/requests", {"company": "labs", "actor": "Tech",
                                            "fields": {"display_name": "Typo Co"}})
        status, rejected, _ = call(f"/api/requests/{req3['id']}/reject", {"actor": "Accounting", "note": "typo"})
        self.assertEqual((status, rejected["status"]), (200, "rejected"))
        self.assertEqual(call("/api/requests?status=pending")[1], [])

        # update, deactivate, reactivate
        chevron = call("/api/customers?q=chevron")[1][0]["files"][0]
        path = f"/api/customers/labs/{chevron['qb_id']}"
        self.assertEqual(call(path, {"actor": "Accounting", "fields": {"email": "ap@chevron.example"}})[0], 200)
        self.assertEqual(call(path, {"actor": "Accounting", "fields": {"phone": "310-555-0100"}})[0], 200)
        remote = fake.realms["111"]["customers"][chevron["qb_id"]]
        self.assertEqual(remote["PrimaryEmailAddr"]["Address"], "ap@chevron.example")
        self.assertEqual(remote["SyncToken"], "2")
        self.assertEqual(call("/api/customers?q=chevron")[1][0]["files"][0]["phone"], "310-555-0100")
        self.assertEqual(call(path, {"actor": "", "fields": {"email": "x@y.z"}})[0], 400)
        self.assertEqual(call(path + "/active", {"actor": "Accounting", "active": False})[0], 200)
        self.assertFalse(remote["Active"])
        self.assertEqual(call("/api/customers?q=chevron")[1], [])
        self.assertEqual(call(path + "/active", {"actor": "Accounting", "active": True})[0], 200)
        self.assertEqual(len(call("/api/customers?q=chevron")[1]), 1)

        # rename in QuickBooks carries through on sync, register ID unchanged
        before = call("/api/customers?q=chevron")[1][0]["id"]
        remote["DisplayName"] = "Chevron Products Company"
        call("/api/sync", {"company": "labs", "actor": "Ed"})
        after = call("/api/customers?q=chevron%20products%20company")[1][0]
        self.assertEqual((after["id"], after["name"]), (before, "Chevron Products Company"))

        # labs-sg bills in USD: a blank currency there becomes USD; other files and explicit values are kept
        files = {f["company"]: f for f in call("/api/status")[1]["files"]}
        self.assertEqual((files["labs-sg"]["default_currency"], files["labs"]["default_currency"]), ("USD", None))
        cur = lambda company, name, **extra: call("/api/requests", {"company": company, "actor": "Ed",
                                                  "fields": {"display_name": name, **extra}})[1]
        sg_blank, sg_sgd, us_blank = cur("labs-sg", "Cur Test A"), cur("labs-sg", "Cur Test B", currency="sgd"), cur("labs", "Cur Test C")
        self.assertEqual((sg_blank["fields"]["currency"], sg_sgd["fields"]["currency"], us_blank["fields"].get("currency")),
                         ("USD", "sgd", None))
        approved = call(f"/api/requests/{sg_blank['id']}/approve", {"actor": "Ed"})[1]
        self.assertEqual(fake.realms["222"]["customers"][approved["request"]["qb_id"]]["CurrencyRef"], {"value": "USD"})
        for r in (sg_sgd, us_blank):
            call(f"/api/requests/{r['id']}/reject", {"actor": "Ed"})

        # expired access token: refreshed automatically, new refresh token kept
        old = db.row("SELECT refresh_token FROM connections WHERE company='labs'")["refresh_token"]
        fake.valid_tokens.clear()
        self.assertEqual(call("/api/sync", {"company": "labs", "actor": "Ed"})[0], 200)
        new = db.row("SELECT refresh_token FROM connections WHERE company='labs'")["refresh_token"]
        self.assertNotEqual(old, new)

        # refresh token no longer valid: clear message telling the user to reconnect
        fake.valid_tokens.clear()
        fake.refresh_tokens.clear()
        status, body, _ = call("/api/sync", {"company": "labs-sg", "actor": "Ed"})
        self.assertEqual(status, 400)
        self.assertIn("Connect", body["error"])

        # a third QuickBooks file works the same way, added only through the COMPANIES setting
        self.assertEqual(len(call("/api/status")[1]["files"]), 3)
        self.assertEqual(connect("labs-3", "222")[0], 400)              # already linked as labs-sg
        self.assertEqual(connect("labs-3", "333")[0], 302)
        self.assertEqual(call("/api/sync", {"company": "labs-3", "actor": "Ed"})[1][0]["customers"], 2)
        maersk = call("/api/customers?q=maersk")[1]
        self.assertEqual(len(maersk), 1)
        self.assertEqual({f["company"] for f in maersk[0]["files"]}, {"labs", "labs-sg", "labs-3"})

        # relinking a file to a different QuickBooks company forgets the old records, whose IDs
        # mean nothing there, and relinks customers by name so Register IDs carry over
        maersk_id = maersk[0]["id"]
        old_shell = next(f for f in call("/api/customers?q=shell")[1][0]["files"])
        fake.realms["444"] = {"name": "Sandbox Singapore", "customers": {}}
        fake.realms["444"]["customers"][old_shell["qb_id"]] = {          # same ID, different customer
            "Id": old_shell["qb_id"], "SyncToken": "0", "Active": True, "DisplayName": "Maersk Oil Trading Inc"}
        self.assertEqual(connect("labs-3", "444")[0], 302)
        self.assertEqual(call("/api/customers?q=shell")[1], [])
        self.assertEqual(call("/api/sync", {"company": "labs-3", "actor": "Ed"})[1][0]["customers"], 1)
        maersk = call("/api/customers?q=maersk")[1]
        self.assertEqual((len(maersk), maersk[0]["id"]), (1, maersk_id))
        self.assertIn("labs-3", {f["company"] for f in maersk[0]["files"]})
        self.assertEqual(call("/api/customers?q=shell")[1], [])
        self.assertTrue(any(e["action"] == "relinked" for e in call("/api/log")[1]))

        # safety: other sites cannot post, unknown routes 404, bad state rejected, log filled
        self.assertEqual(call("/api/sync", {}, {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(call("/api/nope")[0], 404)
        self.assertEqual(call("/callback?code=a&state=bogus&realmId=111")[0], 400)
        self.assertEqual(call("/connect/unknown")[0], 400)
        actions = {e["action"] for e in call("/api/log")[1]}
        self.assertTrue({"connected", "sync", "request_created", "request_approved", "request_rejected",
                         "customer_updated", "customer_deactivated", "customer_reactivated"} <= actions)
        self.assertEqual(call("/api/status")[0], 200)


if __name__ == "__main__":
    unittest.main()
