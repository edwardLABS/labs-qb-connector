"""Customer management: sync from QuickBooks, search, duplicate warnings,
new-customer requests with approval, updates and deactivation."""
import difflib
import json
import re
import time

from . import config, db
from .intuit import QBError, api, query_all

FIELDS = ("display_name", "company_name", "email", "phone", "addr_line1", "addr_line2",
          "city", "state", "postal_code", "country", "currency", "notes")

_SUFFIXES = {"inc", "incorporated", "llc", "ltd", "limited", "co", "corp", "corporation",
             "company", "pte", "plc", "gmbh", "sa", "bv", "the"}


def _strict_key(name):
    """Same customer only if the names match apart from case, spacing and punctuation."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).split())


def _loose_key(name):
    """For 'did you mean' warnings: also ignores Inc, LLC, Pte, Ltd and the like."""
    words = [w for w in _strict_key(name).split() if w not in _SUFFIXES]
    return " ".join(words) or _strict_key(name)


def _check_company(company):
    if company not in config.COMPANIES:
        raise QBError("Unknown QuickBooks file.")


# ---------- QuickBooks <-> local shapes ----------

def _to_qb(fields):
    body = {}
    simple = {"display_name": "DisplayName", "company_name": "CompanyName", "notes": "Notes"}
    for ours, theirs in simple.items():
        if ours in fields:
            body[theirs] = fields[ours] or ""
    if "email" in fields:
        body["PrimaryEmailAddr"] = {"Address": fields["email"] or ""}
    if "phone" in fields:
        body["PrimaryPhone"] = {"FreeFormNumber": fields["phone"] or ""}
    addr_map = {"addr_line1": "Line1", "addr_line2": "Line2", "city": "City",
                "state": "CountrySubDivisionCode", "postal_code": "PostalCode", "country": "Country"}
    addr = {theirs: fields[ours] or "" for ours, theirs in addr_map.items() if ours in fields}
    if addr:
        body["BillAddr"] = addr
    if fields.get("currency"):
        body["CurrencyRef"] = {"value": fields["currency"].upper()}
    return body


def _save_qb_customer(company, c):
    """Insert or update one QuickBooks customer locally and return its register customer id."""
    qb_id = str(c["Id"])
    name = c.get("DisplayName") or ""
    addr = c.get("BillAddr") or {}
    values = {
        "display_name": name,
        "full_name": c.get("FullyQualifiedName"),
        "company_name": c.get("CompanyName"),
        "email": (c.get("PrimaryEmailAddr") or {}).get("Address"),
        "phone": (c.get("PrimaryPhone") or {}).get("FreeFormNumber"),
        "bill_addr": json.dumps({k: addr[k] for k in ("Line1", "Line2", "City",
                                 "CountrySubDivisionCode", "PostalCode", "Country") if addr.get(k)}),
        "currency": (c.get("CurrencyRef") or {}).get("value"),
        "parent_qb_id": (c.get("ParentRef") or {}).get("value"),
        "active": 1 if c.get("Active", True) else 0,
        "sync_token": str(c.get("SyncToken", "")),
    }
    existing = db.row("SELECT customer_id FROM qb_customers WHERE company=? AND qb_id=?",
                      (company, qb_id))
    if existing:
        customer_id = existing["customer_id"]
        sets = ", ".join(f"{k}=?" for k in values)
        db.run(f"UPDATE qb_customers SET {sets} WHERE company=? AND qb_id=?",
               (*values.values(), company, qb_id))
        # A rename in QuickBooks carries through when this is the customer's only file.
        links = db.row("SELECT COUNT(*) AS n FROM qb_customers WHERE customer_id=?", (customer_id,))["n"]
        if links == 1:
            db.run("UPDATE customers SET name=?, name_key=? WHERE id=?",
                   (name, _strict_key(name), customer_id))
        return customer_id

    # New to us: link to the same customer in the other file if the name matches exactly.
    match = db.row(
        "SELECT c.id FROM customers c WHERE c.name_key=? AND NOT EXISTS"
        " (SELECT 1 FROM qb_customers q WHERE q.customer_id=c.id AND q.company=?)",
        (_strict_key(name), company))
    customer_id = match["id"] if match else db.insert(
        "INSERT INTO customers (name, name_key) VALUES (?,?)", (name, _strict_key(name)))
    cols = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    db.run(f"INSERT INTO qb_customers (company, qb_id, customer_id, {cols}) VALUES (?,?,?,{marks})",
           (company, qb_id, customer_id, *values.values()))
    return customer_id


# ---------- sync ----------

def sync(company, actor=None):
    _check_company(company)
    found = query_all(company, "Customer", "where Active in (true, false)")
    for c in found:
        _save_qb_customer(company, c)
    db.run("UPDATE connections SET last_sync_at=? WHERE company=?", (int(time.time()), company))
    db.log("sync", actor=actor, company=company, detail={"customers": len(found)})
    return {"company": company, "customers": len(found)}


# ---------- search ----------

def search(q="", company=None, include_inactive=False, limit=200):
    sql = ("SELECT c.id, c.name, q.company, q.qb_id, q.display_name, q.full_name, q.company_name,"
           " q.email, q.phone, q.bill_addr, q.currency, q.active"
           " FROM customers c JOIN qb_customers q ON q.customer_id = c.id")
    where, args = [], []
    if company:
        where.append("q.company = ?")
        args.append(company)
    if not include_inactive:
        where.append("q.active = 1")
    if where:
        sql += " WHERE " + " AND ".join(where)
    needle = (q or "").strip().lower()
    grouped = {}
    for r in db.rows(sql + " ORDER BY lower(c.name), c.id", args):
        hay = " ".join(str(r[k] or "") for k in ("name", "display_name", "company_name", "email")).lower()
        if needle and needle not in hay:
            continue
        item = grouped.setdefault(r["id"], {"id": r["id"], "name": r["name"], "files": []})
        item["files"].append({
            "company": r["company"], "company_label": config.COMPANIES.get(r["company"], r["company"]),
            "qb_id": r["qb_id"], "display_name": r["display_name"], "full_name": r["full_name"],
            "company_name": r["company_name"], "email": r["email"], "phone": r["phone"],
            "bill_addr": json.loads(r["bill_addr"] or "{}"), "currency": r["currency"],
            "active": bool(r["active"]),
        })
    return list(grouped.values())[:limit]


def register_list(q="", include_inactive=False, with_files=False):
    """The shared customer list for other LABS apps: [{id, name, active}], by name.
    active = active in at least one QuickBooks file. with_files adds
    files: {company: {qb_id, display_name, active}} for each file the customer is in."""
    sql = ("SELECT c.id, c.name, MAX(q.active) AS active FROM customers c"
           " JOIN qb_customers q ON q.customer_id = c.id GROUP BY c.id, c.name ORDER BY lower(c.name), c.id")
    needle = (q or "").strip().lower()
    out = []
    for r in db.rows(sql):
        active = bool(r["active"])
        if (active or include_inactive) and needle in r["name"].lower():
            out.append({"id": r["id"], "name": r["name"], "active": active})
    if with_files and out:
        by_id = {c["id"]: {**c, "files": {}} for c in out}
        for f in db.rows("SELECT customer_id, company, qb_id, display_name, active, currency FROM qb_customers"):
            c = by_id.get(f["customer_id"])
            if c is not None:
                c["files"][f["company"]] = {"qb_id": f["qb_id"], "display_name": f["display_name"],
                                            "active": bool(f["active"]), "currency": f["currency"]}
        out = list(by_id.values())
    return out


def similar(name, limit=8):
    """Existing customers whose names look like `name`, best match first."""
    strict, loose = _strict_key(name), _loose_key(name)
    if len(loose) < 3:
        return []
    out = []
    for r in db.rows("SELECT company, qb_id, customer_id, display_name, active FROM qb_customers"):
        other = _loose_key(r["display_name"])
        score = difflib.SequenceMatcher(None, loose, other).ratio()
        if loose in other or other in loose:
            score = max(score, 0.9)
        exact = _strict_key(r["display_name"]) == strict
        if exact or score >= 0.75:
            out.append({"company": r["company"],
                        "company_label": config.COMPANIES.get(r["company"], r["company"]),
                        "qb_id": r["qb_id"], "customer_id": r["customer_id"],
                        "display_name": r["display_name"],
                        "active": bool(r["active"]), "exact": exact, "score": round(score, 2)})
    out.sort(key=lambda m: (not m["exact"], -m["score"], m["display_name"].lower()))
    return out[:limit]


def register_similar(name, limit=8):
    """similar(), one entry per register customer: [{id, name, active, exact, score}], best first."""
    out, seen = [], {}
    for m in similar(name, limit=50):
        cid = m["customer_id"]
        if cid in seen:
            seen[cid]["active"] = seen[cid]["active"] or m["active"]
            continue
        c = db.row("SELECT name FROM customers WHERE id=?", (cid,))
        seen[cid] = {"id": cid, "name": c["name"] if c else m["display_name"], "active": m["active"],
                     "exact": m["exact"], "score": m["score"]}
        out.append(seen[cid])
    return out[:limit]


# ---------- new-customer requests ----------

def _clean(fields):
    cleaned = {k: str(fields[k]).strip() for k in FIELDS if fields.get(k) is not None}
    return {k: v for k, v in cleaned.items() if v}


def _request_view(r):
    r = dict(r)
    r["fields"] = json.loads(r["fields"])
    r["company_label"] = config.COMPANIES.get(r["company"], r["company"])
    return r


def create_request(company, fields, requested_by, job_ref=None, via=None):
    _check_company(company)
    fields = _clean(fields)
    if not fields.get("currency") and config.DEFAULT_CURRENCIES.get(company):
        fields["currency"] = config.DEFAULT_CURRENCIES[company]
    if not fields.get("display_name"):
        raise QBError("Customer name is required.")
    if not (requested_by or "").strip():
        raise QBError("Enter your name so accounting knows who asked.")
    key = _strict_key(fields["display_name"])
    for r in db.rows("SELECT display_name, active FROM qb_customers WHERE company=?", (company,)):
        if _strict_key(r["display_name"]) == key:
            state = "" if r["active"] else " (currently inactive)"
            raise QBError(f"\"{r['display_name']}\" already exists in "
                          f"{config.COMPANIES[company]}{state}.")
    for r in db.rows("SELECT fields FROM requests WHERE company=? AND status='pending'", (company,)):
        if _strict_key(json.loads(r["fields"]).get("display_name")) == key:
            raise QBError("There is already a pending request for this customer.")
    job_ref = (job_ref or "").strip()[:60] or None
    req_id = db.insert(
        "INSERT INTO requests (company, fields, requested_by, requested_at, job_ref, requested_via)"
        " VALUES (?,?,?,?,?,?)",
        (company, json.dumps(fields), requested_by.strip(), int(time.time()), job_ref, via))
    actor = f"{requested_by.strip()} via job log ({via})" if via else requested_by
    detail = {"request": req_id, "name": fields["display_name"]}
    if job_ref:
        detail["job_ref"] = job_ref
    db.log("request_created", actor=actor, company=company, detail=detail)
    return get_request(req_id)


def get_request(req_id):
    r = db.row("SELECT * FROM requests WHERE id=?", (req_id,))
    if not r:
        raise QBError("Request not found.")
    return _request_view(r)


def list_requests(status=None):
    if status:
        found = db.rows("SELECT * FROM requests WHERE status=? ORDER BY id DESC", (status,))
    else:
        found = db.rows("SELECT * FROM requests ORDER BY id DESC LIMIT 200")
    return [_request_view(r) for r in found]


def approve_request(req_id, approved_by, changes=None):
    """Create the customer in QuickBooks. `changes` lets accounting fix the name or details first."""
    if not (approved_by or "").strip():
        raise QBError("Enter your name to approve.")
    req = get_request(req_id)
    if req["status"] != "pending":
        raise QBError(f"This request was already {req['status']}.")
    fields = {**req["fields"], **_clean(changes or {})}
    company = req["company"]
    try:
        created = api(company, "POST", "customer", body=_to_qb(fields))["Customer"]
    except QBError as err:
        if err.code == "6240":
            raise QBError(f"QuickBooks already has a customer, vendor or employee named "
                          f"\"{fields['display_name']}\". Change the name or reject the request.",
                          code=err.code)
        raise
    customer_id = _save_qb_customer(company, created)
    db.run("UPDATE requests SET status='approved', fields=?, decided_by=?, decided_at=?, qb_id=?,"
           " register_id=? WHERE id=?", (json.dumps(fields), approved_by.strip(), int(time.time()),
                                         str(created["Id"]), customer_id, req_id))
    db.log("request_approved", actor=approved_by, company=company,
           detail={"request": req_id, "name": fields["display_name"], "qb_id": str(created["Id"])})
    return {"request": get_request(req_id), "customer_id": customer_id}


def use_existing(req_id, decided_by, customer_id):
    """Close a request by pointing it at a customer already in the register. Nothing is written
    to QuickBooks."""
    if not (decided_by or "").strip():
        raise QBError("Enter your name to decide.")
    req = get_request(req_id)
    if req["status"] != "pending":
        raise QBError(f"This request was already {req['status']}.")
    try:
        customer_id = int(customer_id)
    except (TypeError, ValueError):
        raise QBError("Choose the existing customer to use.")
    customer = db.row("SELECT id, name FROM customers WHERE id=?", (customer_id,))
    if not customer:
        raise QBError("That customer is not in the register.")
    db.run("UPDATE requests SET status='approved', merged=1, register_id=?, decided_by=?, decided_at=?"
           " WHERE id=?", (customer_id, decided_by.strip(), int(time.time()), req_id))
    db.log("request_merged", actor=decided_by, company=req["company"],
           detail={"request": req_id, "name": req["fields"].get("display_name"),
                   "customer_id": customer_id, "customer_name": customer["name"]})
    return get_request(req_id)


def find_duplicate(company, display_name):
    """For callers that want to recover by themselves: what an identical name already matches.
    Returns ("exists", register id, name), ("pending", request id, name) or None."""
    _check_company(company)
    key = _strict_key(display_name)
    if not key:
        return None
    for r in db.rows("SELECT customer_id, display_name FROM qb_customers WHERE company=?", (company,)):
        if _strict_key(r["display_name"]) == key:
            return ("exists", r["customer_id"], r["display_name"])
    for r in db.rows("SELECT id, fields FROM requests WHERE company=? AND status='pending'", (company,)):
        name = json.loads(r["fields"]).get("display_name")
        if _strict_key(name) == key:
            return ("pending", r["id"], name)
    return None


def request_statuses(ids):
    """Where each request stands, for the job log."""
    found = {}
    if ids:
        marks = ",".join("?" * len(ids))
        for r in db.rows(f"SELECT * FROM requests WHERE id IN ({marks})", tuple(ids)):
            register_id = r["register_id"]
            if r["status"] == "approved" and register_id is None and r["qb_id"]:  # approved before this column
                q = db.row("SELECT customer_id FROM qb_customers WHERE company=? AND qb_id=?",
                           (r["company"], r["qb_id"]))
                register_id = q and q["customer_id"]
            found[r["id"]] = {"request_id": r["id"], "status": r["status"], "register_id": register_id,
                              "merged": bool(r["merged"]), "note": r["decision_note"],
                              "decided_at": r["decided_at"], "job_ref": r["job_ref"]}
    return [found.get(i) or {"request_id": i, "status": "not_found"} for i in ids]


def reject_request(req_id, rejected_by, note=""):
    if not (rejected_by or "").strip():
        raise QBError("Enter your name to reject.")
    req = get_request(req_id)
    if req["status"] != "pending":
        raise QBError(f"This request was already {req['status']}.")
    db.run("UPDATE requests SET status='rejected', decided_by=?, decided_at=?, decision_note=?"
           " WHERE id=?", (rejected_by.strip(), int(time.time()), note, req_id))
    db.log("request_rejected", actor=rejected_by, company=req["company"],
           detail={"request": req_id, "name": req["fields"].get("display_name"), "note": note})
    return get_request(req_id)


# ---------- changes to existing customers ----------

def _sparse_update(company, qb_id, body, actor, action, detail):
    _check_company(company)
    if not (actor or "").strip():
        raise QBError("Enter your name to make changes.")
    # QuickBooks rejects an update unless it carries the record's current version number.
    current = api(company, "GET", f"customer/{qb_id}")["Customer"]
    body = {**body, "Id": current["Id"], "SyncToken": current["SyncToken"], "sparse": True}
    updated = api(company, "POST", "customer", body=body)["Customer"]
    _save_qb_customer(company, updated)
    db.log(action, actor=actor, company=company, detail={"qb_id": str(qb_id), **detail})
    return updated


def update_customer(company, qb_id, fields, actor):
    fields = {k: str(v).strip() for k, v in fields.items() if k in FIELDS and v is not None}
    fields.pop("currency", None)  # QuickBooks does not allow changing a customer's currency
    if not fields:
        raise QBError("Nothing to change.")
    if "display_name" in fields and not fields["display_name"]:
        raise QBError("Customer name cannot be blank.")
    _sparse_update(company, qb_id, _to_qb(fields), actor, "customer_updated", {"fields": fields})
    return {"ok": True}


def set_active(company, qb_id, active, actor):
    _sparse_update(company, qb_id, {"Active": bool(active)}, actor,
                   "customer_reactivated" if active else "customer_deactivated", {})
    return {"ok": True}
