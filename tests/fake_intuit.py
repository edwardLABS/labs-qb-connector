"""A stand-in for Intuit's servers so the connector can be tested without real credentials."""
import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeIntuit:
    def __init__(self):
        self.realms = {
            "111": {"name": "Sandbox LA Bunker Surveyors", "customers": {}},
            "222": {"name": "Sandbox LA Singapore Bunker Surveyors", "customers": {}},
            "333": {"name": "Sandbox Third File", "customers": {}},
        }
        self.next_id = 1
        self.token_n = 0
        self.valid_tokens = set()
        self.refresh_tokens = set()
        for realm, names in {"111": ["Chevron Marine Products LLC", "Maersk Oil Trading Inc",
                                     "Old Customer"],
                             "222": ["Maersk Oil Trading Inc", "Vitol Asia Pte Ltd"],
                             "333": ["Maersk Oil Trading Inc", "Shell Trading Company"]}.items():
            for n in names:
                self.add(realm, {"DisplayName": n})
        self.realms["111"]["customers"]["3"]["Active"] = False
        self.realms["222"]["departments"] = [
            {"Id": "1", "Name": "Singapore", "FullyQualifiedName": "Singapore", "Active": True},
            {"Id": "2", "Name": "Korea", "FullyQualifiedName": "Korea", "Active": True},
            {"Id": "3", "Name": "Old Place", "FullyQualifiedName": "Old Place", "Active": False}]
        self.department_queries = 0

    def add(self, realm, body):
        c = {"Id": str(self.next_id), "SyncToken": "0", "Active": True,
             "FullyQualifiedName": body.get("DisplayName"), **body}
        self.next_id += 1
        self.realms[realm]["customers"][c["Id"]] = c
        return c

    def issue(self):
        self.token_n += 1
        at, rt = f"at-{self.token_n}", f"rt-{self.token_n}"
        self.valid_tokens.add(at)
        self.refresh_tokens.add(rt)
        return {"access_token": at, "refresh_token": rt, "expires_in": 3600,
                "x_refresh_token_expires_in": 8640000, "token_type": "bearer"}

    def serve(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def out(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("intuit_tid", "tid-test-123")
                self.end_headers()
                self.wfile.write(data)

            def fault(self, code, message, status=400):
                self.out(status, {"Fault": {"Error": [{"Message": message, "Detail": message,
                                                       "code": code}], "type": "ValidationFault"}})

            def authed(self):
                token = (self.headers.get("Authorization") or "").replace("Bearer ", "")
                if token in fake.valid_tokens:
                    return True
                self.out(401, {"fault": {"error": [{"message": "AuthenticationFailed", "code": "3200"}]}})
                return False

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                url = urllib.parse.urlparse(self.path)
                if url.path == "/token":
                    form = dict(urllib.parse.parse_qsl(raw.decode()))
                    if form.get("grant_type") == "refresh_token" and \
                            form.get("refresh_token") not in fake.refresh_tokens:
                        return self.out(400, {"error": "invalid_grant"})
                    fake.refresh_tokens.discard(form.get("refresh_token"))  # rotate
                    return self.out(200, fake.issue())
                m = re.fullmatch(r"/v3/company/(\d+)/customer", url.path)
                if m and self.authed():
                    realm, body = m.group(1), json.loads(raw)
                    store = fake.realms[realm]["customers"]
                    if body.get("Id"):
                        cur = store[body["Id"]]
                        if body.get("SyncToken") != cur["SyncToken"]:
                            return self.fault("5010", "Stale Object Error")
                        cur.update({k: v for k, v in body.items() if k != "sparse"})
                        cur["SyncToken"] = str(int(cur["SyncToken"]) + 1)
                        return self.out(200, {"Customer": cur})
                    if any(c["DisplayName"].lower() == body["DisplayName"].lower() for c in store.values()):
                        return self.fault("6240", "Duplicate Name Exists Error")
                    return self.out(200, {"Customer": fake.add(realm, body)})

            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                if not self.authed():
                    return
                m = re.fullmatch(r"/v3/company/(\d+)/(companyinfo|customer|query)(?:/(\d+))?", url.path)
                realm, kind, ident = m.groups()
                if kind == "companyinfo":
                    return self.out(200, {"CompanyInfo": {"CompanyName": fake.realms[realm]["name"]}})
                if kind == "customer":
                    return self.out(200, {"Customer": fake.realms[realm]["customers"][ident]})
                q = urllib.parse.parse_qs(url.query)["query"][0]
                start = int(re.search(r"STARTPOSITION (\d+)", q).group(1))
                size = int(re.search(r"MAXRESULTS (\d+)", q).group(1))
                if "from Department" in q:
                    fake.department_queries += 1
                    deps = [d for d in fake.realms[realm].get("departments", [])
                            if d["Active"] or "Active = true" not in q][start - 1:start - 1 + size]
                    return self.out(200, {"QueryResponse": {"Department": deps} if deps else {}})
                everyone = list(fake.realms[realm]["customers"].values())
                if "Active in (true, false)" not in q:
                    everyone = [c for c in everyone if c["Active"]]
                page = everyone[start - 1:start - 1 + size]
                self.out(200, {"QueryResponse": {"Customer": page} if page else {}})

        server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server
