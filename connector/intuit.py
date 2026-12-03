"""Talks to Intuit: sign-in (OAuth 2.0), token refresh, and QuickBooks Online API calls."""
import base64
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config, db

_refresh_lock = threading.Lock()
_ENC = "enc:"


def _cipher():
    from cryptography.fernet import Fernet
    return Fernet(config.TOKEN_KEY.encode())


def _seal(token):
    """Encrypt a token before it is stored (when a TOKEN_KEY is configured)."""
    if not config.TOKEN_KEY:
        return token
    return _ENC + _cipher().encrypt(token.encode()).decode()


def _unseal(stored):
    if not stored or not stored.startswith(_ENC):
        return stored
    return _cipher().decrypt(stored[len(_ENC):].encode()).decode()


class QBError(Exception):
    def __init__(self, message, code=None, status=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def _http(method, url, headers, data=None):
    """Returns (status, body, intuit_tid). intuit_tid is Intuit's id for the call, for support."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read(), resp.headers.get("intuit_tid")
    except urllib.error.HTTPError as err:
        return err.code, err.read(), err.headers.get("intuit_tid") if err.headers else None
    except (urllib.error.URLError, TimeoutError) as err:
        _log_error(None, "network", None, None, str(getattr(err, "reason", err)), None)
        raise QBError(f"Could not reach QuickBooks: {getattr(err, 'reason', err)}")


def _log_error(company, call, status, code, message, tid):
    """Keep every QuickBooks error in the activity log, with Intuit's intuit_tid for support."""
    try:
        db.log("qb_error", company=company, detail={
            "call": call, "status": status, "code": code, "message": message, "intuit_tid": tid})
    except Exception:  # logging must never hide the original error
        pass


def _json(raw):
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


# ---------- sign-in ----------

def authorize_url(company):
    if company not in config.COMPANIES:
        raise QBError("Unknown QuickBooks file.")
    if not config.CLIENT_ID or not config.CLIENT_SECRET:
        raise QBError("CLIENT_ID and CLIENT_SECRET must be filled in settings.txt first.")
    state = secrets.token_urlsafe(24)
    db.run("DELETE FROM oauth_states WHERE created_at < ?", (int(time.time()) - 900,))
    db.run("INSERT INTO oauth_states (state, company, created_at) VALUES (?,?,?)",
           (state, company, int(time.time())))
    return config.AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": config.CLIENT_ID,
        "response_type": "code",
        "scope": config.SCOPE,
        "redirect_uri": config.REDIRECT_URI,
        "state": state,
    })


def _token_request(form):
    basic = base64.b64encode(f"{config.CLIENT_ID}:{config.CLIENT_SECRET}".encode()).decode()
    status, raw, tid = _http("POST", config.TOKEN_URL, {
        "Authorization": "Basic " + basic,
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
    }, urllib.parse.urlencode(form).encode())
    data = _json(raw)
    if status != 200 or "access_token" not in data:
        _log_error(None, "token " + form.get("grant_type", ""), status, data.get("error"),
                   data.get("error_description") or data.get("error"), tid)
        raise QBError(data.get("error_description") or data.get("error")
                      or f"QuickBooks sign-in failed (HTTP {status}).",
                      code=data.get("error"), status=status)
    return data


def _token_columns(data):
    now = int(time.time())
    return (_seal(data["access_token"]), now + int(data.get("expires_in", 3600)),
            _seal(data["refresh_token"]), now + int(data.get("x_refresh_token_expires_in", 0)))


def complete_sign_in(state, code, realm_id, actor=None):
    """Finish the Connect step. Returns the company key that was connected."""
    pending = db.row("SELECT company FROM oauth_states WHERE state = ?", (state,))
    if not pending:
        raise QBError("This sign-in link has expired. Click Connect again.")
    db.run("DELETE FROM oauth_states WHERE state = ?", (state,))
    company = pending["company"]

    other = db.row("SELECT company FROM connections WHERE realm_id = ? AND company != ?",
                   (realm_id, company))
    if other:
        raise QBError(
            f"That QuickBooks company is already connected as "
            f"\"{config.COMPANIES[other['company']]}\". Choose the other company when signing in.")

    data = _token_request({"grant_type": "authorization_code", "code": code,
                           "redirect_uri": config.REDIRECT_URI})
    before = db.row("SELECT realm_id, qb_company_name FROM connections WHERE company = ?", (company,))
    if before and before["realm_id"] != realm_id:
        # Linked to a different QuickBooks company (e.g. sandbox to real file): the old records'
        # IDs mean nothing in the new company, and could collide with its IDs. Forget them; the
        # next sync relinks customers by name, so their Register IDs carry over.
        db.run("DELETE FROM qb_customers WHERE company = ?", (company,))
        db.log("relinked", actor=actor, company=company,
               detail={"old_realm_id": before["realm_id"], "old_qb_company_name": before["qb_company_name"],
                       "new_realm_id": realm_id})
    db.run(
        "INSERT INTO connections (company, realm_id, access_token, access_expires_at,"
        " refresh_token, refresh_expires_at, connected_at) VALUES (?,?,?,?,?,?,?)"
        " ON CONFLICT(company) DO UPDATE SET realm_id=excluded.realm_id,"
        " access_token=excluded.access_token, access_expires_at=excluded.access_expires_at,"
        " refresh_token=excluded.refresh_token, refresh_expires_at=excluded.refresh_expires_at,"
        " connected_at=excluded.connected_at, qb_company_name=NULL",
        (company, realm_id, *_token_columns(data), int(time.time())))
    try:
        info = api(company, "GET", f"companyinfo/{realm_id}")
        name = (info.get("CompanyInfo") or {}).get("CompanyName")
        db.run("UPDATE connections SET qb_company_name = ? WHERE company = ?", (name, company))
    except QBError:
        name = None
    db.log("connected", actor=actor, company=company, detail={"realm_id": realm_id, "qb_company_name": name})
    return company


def _access_token(company, force=False):
    with _refresh_lock:
        conn = db.row("SELECT * FROM connections WHERE company = ?", (company,))
        if not conn:
            raise QBError(f"{config.COMPANIES.get(company, company)} is not connected to QuickBooks yet.")
        if not force and conn["access_expires_at"] - 60 > time.time():
            return _unseal(conn["access_token"])
        try:
            data = _token_request({"grant_type": "refresh_token",
                                   "refresh_token": _unseal(conn["refresh_token"])})
        except QBError as err:
            if err.code == "invalid_grant":
                raise QBError(f"The connection to {config.COMPANIES[company]} has expired. "
                              "Click Connect to sign in again.", code="reconnect")
            raise
        # Intuit can hand back a new refresh token; always keep the latest one.
        db.run("UPDATE connections SET access_token=?, access_expires_at=?, refresh_token=?,"
               " refresh_expires_at=? WHERE company=?", (*_token_columns(data), company))
        return data["access_token"]


# ---------- API calls ----------

def api(company, method, path, params=None, body=None, _retried=False):
    token = _access_token(company)
    realm = db.row("SELECT realm_id FROM connections WHERE company = ?", (company,))["realm_id"]
    query = dict(params or {})
    query["minorversion"] = config.MINOR_VERSION
    url = f"{config.API_BASE}/v3/company/{realm}/{path}?{urllib.parse.urlencode(query)}"
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    status, raw, tid = _http(method, url, headers, data)
    if status == 401 and not _retried:
        _access_token(company, force=True)
        return api(company, method, path, params, body, _retried=True)
    payload = _json(raw)
    fault = payload.get("Fault") or payload.get("fault")
    if status >= 400 or fault:
        errors = (fault or {}).get("Error") or (fault or {}).get("error") or [{}]
        first = errors[0]
        message = first.get("Detail") or first.get("detail") or first.get("Message") \
            or first.get("message") or f"QuickBooks returned an error (HTTP {status})."
        _log_error(company, f"{method} {path.split('?')[0]}", status, str(first.get("code", "")), message, tid)
        if tid:
            message += f" (QuickBooks reference {tid})"
        raise QBError(message, code=str(first.get("code", "")), status=status)
    return payload


def query_all(company, entity, where=""):
    """Run a query and follow the pages until everything is returned."""
    found, start = [], 1
    while True:
        sql = f"select * from {entity} {where} STARTPOSITION {start} MAXRESULTS {config.PAGE_SIZE}"
        page = (api(company, "GET", "query", {"query": " ".join(sql.split())})
                .get("QueryResponse") or {}).get(entity) or []
        found.extend(page)
        if len(page) < config.PAGE_SIZE:
            return found
        start += len(page)
