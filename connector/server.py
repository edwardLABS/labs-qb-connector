"""Web app (WSGI): the JSON API the job register will call, plus a test page.

Hosted it is served by gunicorn behind Azure App Service sign-in; on a desktop run.py serves it.
"""
import html
import json
import pathlib
import re
import time
import threading
import urllib.parse

from . import auth, config, customers, db, intuit
from .intuit import QBError

STATIC = pathlib.Path(__file__).parent / "static"
_sync_lock = threading.Lock()


VERSION = "V1.01"   # Ed: every deploy raises this by 0.01


def status(user):
    connections = {c["company"]: c for c in db.rows("SELECT * FROM connections")}
    files = []
    for key, label in config.COMPANIES.items():
        c = connections.get(key)
        count = db.row("SELECT COUNT(*) AS n FROM qb_customers WHERE company=? AND active=1", (key,))["n"]
        files.append({
            "company": key, "label": label, "connected": bool(c),
            "default_currency": config.DEFAULT_CURRENCIES.get(key),
            "qb_company_name": c and c["qb_company_name"], "realm_id": c and c["realm_id"],
            "last_sync_at": c and c["last_sync_at"], "active_customers": count,
        })
    return {"environment": config.ENVIRONMENT, "secret_set": bool(config.CLIENT_SECRET),
            "auth_mode": config.AUTH_MODE, "user": {"name": user.name, "roles": sorted(user.roles)},
            "theme": user_theme(user.name), "version": VERSION, "files": files}


THEMES = ("light", "dark")


def user_theme(name):
    """The person's saved Light/Dark choice (light until they pick)."""
    row = db.row("SELECT theme FROM user_prefs WHERE user_name=?", ((name or "").strip().lower(),)) if name else None
    return row["theme"] if row and row["theme"] in THEMES else "light"


def save_theme(name, theme):
    name = (name or "").strip().lower()
    if theme not in THEMES:
        raise QBError("Theme must be light or dark.")
    if not name:
        raise QBError("Enter your name at the top first so your choice can be saved.")
    db.run("INSERT INTO user_prefs (user_name, theme, updated_at) VALUES (?, ?, ?) "
           "ON CONFLICT (user_name) DO UPDATE SET theme=excluded.theme, updated_at=excluded.updated_at",
           (name, theme, int(time.time())))
    return {"theme": theme}


def log_entries():
    entries = db.rows("SELECT * FROM audit_log ORDER BY id DESC LIMIT 100")
    for e in entries:
        e["detail"] = json.loads(e["detail"]) if e["detail"] else None
        e["company_label"] = config.COMPANIES.get(e["company"], e["company"])
    return entries


class Response(Exception):
    """Raised by handlers to send something other than JSON 200."""

    def __init__(self, code, body=b"", content_type="application/json", headers=None):
        self.code, self.body, self.content_type, self.headers = code, body, content_type, headers or {}


def _page(title, message, code):
    return Response(code, (
        f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title>"
        f"<body style='font-family:system-ui;max-width:560px;margin:80px auto'>"
        f"<h2>{html.escape(title)}</h2><p>{html.escape(message)}</p>"
        f"<p><a href='/'>Back to the connector</a></p>").encode(), "text/html")


def _read_body(environ):
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if not length:
        return {}
    if length > 1_000_000:
        raise QBError("Request is too large.")
    try:
        data = json.loads(environ["wsgi.input"].read(length))
    except ValueError:
        raise QBError("Request body must be JSON.")
    if not isinstance(data, dict):
        raise QBError("Request body must be a JSON object.")
    return data


def _same_origin(environ):
    """Refuse POSTs sent by a page on another site."""
    origin = environ.get("HTTP_ORIGIN")
    if not origin:
        return True
    return urllib.parse.urlparse(origin).netloc == environ.get("HTTP_HOST", "")


OPERATOR = "Los Angeles Bunker Surveyors, Inc., 214 N. Marine Ave., Wilmington, CA 90744, USA"

PUBLIC_PAGES = {
    "/privacy": ("Privacy policy", [
        "The LABS QuickBooks Connector is an internal tool run by " + OPERATOR + " (\"LABS\"). "
        "Only LABS staff can sign in, with their LABS Microsoft 365 accounts.",
        "What it reads and stores: customer records (name, contact person, email, phone, addresses, "
        "currency, active status and QuickBooks ID) from the LABS QuickBooks Online companies, requests "
        "for new customers made by LABS staff, the name of the staff member who made or approved each "
        "change, and the QuickBooks sign-in tokens needed to stay connected.",
        "Why: so LABS staff without QuickBooks access can check whether a customer exists and ask for "
        "one to be added, and so the LABS job log and billing apps use the same customer list.",
        "Where: in a database in Microsoft Azure (United States), reachable only by LABS apps. "
        "QuickBooks sign-in tokens are encrypted. All traffic uses HTTPS.",
        "Sharing: LABS does not sell or share this data with anyone. It is used only by LABS and its "
        "own apps.",
        "Keeping and deleting: customer records stay while the QuickBooks company is connected. "
        "Disconnecting the app from QuickBooks stops all access; LABS can delete the stored data on request.",
        "Questions: write to LABS at the address above.",
    ]),
    "/terms": ("End-user licence agreement", [
        "The LABS QuickBooks Connector is an internal tool of " + OPERATOR + " (\"LABS\"), "
        "for use only by LABS staff and only for LABS business.",
        "Using it, you agree to use it only to look up, request and approve LABS customers in the LABS "
        "QuickBooks Online companies, to keep your sign-in to yourself, and not to copy data out of it "
        "for any other purpose.",
        "LABS may change, suspend or stop the tool at any time. It is provided as is, without warranty.",
        "QuickBooks is a trademark of Intuit Inc. This tool is not made or endorsed by Intuit.",
        "Questions: write to LABS at the address above.",
    ]),
}


def _public_page(path):
    title, paras = PUBLIC_PAGES[path]
    body = "".join(f"<p>{html.escape(p)}</p>" for p in paras)
    return Response(200, (
        f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{html.escape(title)} - LABS QuickBooks Connector</title>"
        f"<body style='font-family:system-ui;max-width:680px;margin:48px auto;padding:0 16px;line-height:1.5'>"
        f"<h1 style='font-size:24px'>{html.escape(title)}</h1><p><b>LABS QuickBooks Connector {VERSION}</b></p>{body}"
        f"<p style='color:#666;font-size:14px'>Last updated 3 December 2026.</p>").encode(), "text/html")


_location_cache = {}
LOCATION_CACHE_SECONDS = 300


def _locations(company):
    if company not in config.COMPANIES:
        raise QBError(f"Unknown QuickBooks file \"{company}\".")
    link = db.row("SELECT realm_id FROM connections WHERE company = ?", (company,))
    if not link:
        raise QBError(f"The {company} QuickBooks file is not connected.", code="not_connected", status=409)
    key = (company, link["realm_id"])
    hit = _location_cache.get(key)
    if hit and time.time() - hit[0] < LOCATION_CACHE_SECONDS:
        return hit[1]
    rows = intuit.query_all(company, "Department", "where Active = true")
    found = sorted(({"id": str(d["Id"]), "name": d.get("FullyQualifiedName") or d.get("Name") or ""}
                    for d in rows), key=lambda d: d["name"].lower())
    _location_cache[key] = (time.time(), found)
    return found


def _get(path, q, environ):
    if path in PUBLIC_PAGES:   # public: Intuit's app listing links to these
        raise _public_page(path)
    user = auth.current_user(environ)
    # Read-only lists other LABS apps (the job log) use. Any signed-in person may read them too.
    if path == "/api/register/customers":
        with_files = q.get("files") == "1"
        if with_files and user.service:
            user.require(auth.BILLING)
        return customers.register_list(q.get("q", ""), q.get("inactive") == "1", with_files)
    if path == "/api/register/companies":
        # Which QuickBooks company each file key is linked to, so other apps can check they
        # are talking to the same company before writing to it.
        if user.service:
            user.require(auth.BILLING)
        linked = {c["company"]: c["realm_id"] for c in db.rows("SELECT company, realm_id FROM connections")}
        return [{"company": key, "realm_id": linked.get(key)} for key in config.COMPANIES]
    if path == "/api/register/similar":
        return customers.register_similar(q.get("name", ""))
    if path == "/api/register/locations":
        # Active QuickBooks Locations of one file (labs-sg by default) so the job log can
        # offer the same list a labs-sg invoice uses. Read straight from QuickBooks, cached briefly.
        if user.service and not (user.roles & {auth.JOBLOG, auth.BILLING}):
            user.require(auth.JOBLOG)
        return _locations(q.get("company") or "labs-sg")
    if path == "/api/register/requests":
        user.require(auth.JOBLOG)
        try:
            ids = list(dict.fromkeys(int(i) for i in q.get("ids", "").split(",") if i.strip()))
        except ValueError:
            raise QBError("ids must be request numbers separated by commas.")
        if not ids or len(ids) > 100:
            raise QBError("Give between 1 and 100 request ids.")
        return customers.request_statuses(ids)
    user.require_person()
    if path == "/":
        raise Response(200, (STATIC / "index.html").read_bytes(), "text/html")
    m = re.fullmatch(r"/connect/([\w-]+)", path)
    if m:
        user.require(auth.ADMIN)
        raise Response(302, headers={"Location": intuit.authorize_url(m.group(1))})
    if path == "/callback":
        user.require(auth.ADMIN)
        if q.get("error"):
            raise QBError("QuickBooks sign-in was cancelled or denied.")
        if not all(q.get(k) for k in ("code", "state", "realmId")):
            raise QBError("QuickBooks did not return the expected sign-in details.")
        intuit.complete_sign_in(q["state"], q["code"], q["realmId"], user.name or None)
        raise Response(302, headers={"Location": "/"})
    if path == "/api/status":
        return status(user)
    if path == "/api/customers":
        return customers.search(q.get("q", ""), q.get("company") or None, q.get("inactive") == "1")
    if path == "/api/similar":
        return customers.similar(q.get("name", ""))
    if path == "/api/requests":
        return customers.list_requests(q.get("status") or None)
    if path == "/api/log":
        return log_entries()
    raise Response(404, json.dumps({"error": "Not found."}).encode())


def _post(path, environ):
    if not _same_origin(environ):
        raise QBError("Requests from other sites are not allowed.", status=403)
    body = _read_body(environ)
    user = auth.current_user(environ, body.get("actor", ""))
    if path == "/api/me/theme":
        user.require_person()
        return save_theme(user.name, str(body.get("theme") or ""))
    if path == "/api/register/requests":
        # The job log asks for a new customer on behalf of one of its users.
        user.require(auth.JOBLOG)
        company, fields = body.get("company", ""), body.get("fields") or {}
        if not isinstance(fields, dict):
            raise QBError("fields must be an object.")
        dup = customers.find_duplicate(company, str(fields.get("display_name") or ""))
        if dup:
            kind, ident, name = dup
            key = "register_id" if kind == "exists" else "request_id"
            raise Response(409, json.dumps({"error": f"\"{name}\" is already {'in the register' if kind == 'exists' else 'waiting for approval'}.",
                                            "code": kind, key: ident, "name": name}).encode())
        req = customers.create_request(company, fields, str(body.get("requested_by") or ""),
                                       job_ref=str(body.get("job_ref") or ""), via=user.name)
        raise Response(201, json.dumps({"request_id": req["id"], "status": req["status"]}).encode())
    if path == "/api/sync" and user.service:
        user.require(auth.BILLING)   # the billing app may refresh QuickBooks IDs it finds stale
    else:
        user.require_person()
    if path == "/api/sync":
        targets = [body["company"]] if body.get("company") else [
            c["company"] for c in db.rows("SELECT company FROM connections")]
        with _sync_lock:
            return [customers.sync(c, user.name) for c in targets]
    if path == "/api/requests":
        raise Response(201, json.dumps(customers.create_request(
            body.get("company", ""), body.get("fields") or {}, user.name)).encode())
    m = re.fullmatch(r"/api/requests/(\d+)/(approve|reject|use-existing)", path)
    if m:
        user.require(auth.APPROVER)
        req_id = int(m.group(1))
        if m.group(2) == "use-existing":
            return customers.use_existing(req_id, user.name, body.get("customer_id"))
        if m.group(2) == "approve":
            with _sync_lock:
                return customers.approve_request(req_id, user.name, body.get("fields"))
        return customers.reject_request(req_id, user.name, body.get("note", ""))
    m = re.fullmatch(r"/api/customers/([\w-]+)/(\w+)(/active)?", path)
    if m:
        user.require(auth.APPROVER)
        company, qb_id, active = m.groups()
        with _sync_lock:
            if active:
                return customers.set_active(company, qb_id, bool(body.get("active")), user.name)
            return customers.update_customer(company, qb_id, body.get("fields") or {}, user.name)
    raise Response(404, json.dumps({"error": "Not found."}).encode())


def app(environ, start_response):
    method = environ["REQUEST_METHOD"]
    path = environ.get("PATH_INFO", "/").rstrip("/") or "/"
    q = {k: v[0] for k, v in urllib.parse.parse_qs(environ.get("QUERY_STRING", "")).items()}
    browser_page = path == "/" or path == "/callback" or path.startswith("/connect/")
    try:
        if method == "GET":
            result = Response(200, json.dumps(_get(path, q, environ)).encode())
        elif method == "POST":
            result = Response(200, json.dumps(_post(path, environ)).encode())
        else:
            result = Response(405, json.dumps({"error": "Method not allowed."}).encode())
    except Response as response:
        result = response
    except QBError as err:
        code = err.status if err.status in (401, 403) else 400
        if browser_page:
            result = _page("Could not continue", err.message, code)
        else:
            result = Response(code, json.dumps({"error": err.message, "code": err.code}).encode())
    except Exception as err:  # keep serving and say what went wrong
        environ["wsgi.errors"].write(f"Unexpected error on {method} {path}: {err!r}\n")
        try:
            db.log("app_error", detail={"call": f"{method} {path}", "message": repr(err)[:500]})
        except Exception:
            pass
        result = Response(500, json.dumps({"error": "Unexpected error. It has been logged."}).encode())

    reasons = {200: "OK", 201: "Created", 302: "Found", 400: "Bad Request", 401: "Unauthorized",
               403: "Forbidden", 404: "Not Found", 409: "Conflict", 405: "Method Not Allowed", 500: "Server Error"}
    headers = [("Content-Type", result.content_type + "; charset=utf-8"),
               ("Content-Length", str(len(result.body))),
               ("Cache-Control", "no-store"),
               ("X-Content-Type-Options", "nosniff"),
               ("X-Frame-Options", "DENY"),
               ("Referrer-Policy", "no-referrer")]
    headers += list(result.headers.items())
    start_response(f"{result.code} {reasons.get(result.code, '')}", headers)
    return [result.body]


def create_app():
    """Check the settings, prepare the database and return the WSGI app."""
    found = config.problems()
    if found:
        raise SystemExit("Refusing to start:\n- " + "\n- ".join(found))
    db.init()
    return app
