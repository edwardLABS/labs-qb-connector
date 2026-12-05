"""Who is making the request and what they may do.

Hosted ("entra"): Azure App Service signs the user in with their Microsoft 365 account
before the request reaches this app, and passes who they are in request headers that
it sets itself (a browser cannot forge them). Roles come from the app roles assigned
to the user in Microsoft Entra.

Desktop ("local"): no sign-in; the name is whatever was typed, and everything is allowed.
"""
import base64
import json

from . import config
from .intuit import QBError

APPROVER = "Approver"   # approve or reject requests, edit customers, make them inactive
ADMIN = "Admin"         # connect the QuickBooks files
JOBLOG = "JobLog"       # the job log app: read customers, request new ones
BILLING = "Billing"     # the billing app: read customers with their QuickBooks IDs, run a sync
ALL_ROLES = (APPROVER, ADMIN)
SERVICE_ROLES = (JOBLOG, BILLING)

_ROLE_CLAIMS = ("roles", "http://schemas.microsoft.com/ws/2008/06/identity/claims/role")


class User:
    def __init__(self, name, roles, service=False):
        self.name = name
        self.roles = set(roles)
        self.service = service   # another app (the job log), not a person

    def require_person(self):
        if self.service:
            raise QBError("This is only available to people signed in with Microsoft 365.",
                          code="forbidden", status=403)

    def require(self, role):
        if role not in self.roles:
            raise QBError(f"Your account does not have the {role} role needed for this.",
                          code="forbidden", status=403)


def current_user(environ, typed_name=""):
    if config.AUTH_MODE != "entra":
        return User((typed_name or "").strip(), ALL_ROLES + SERVICE_ROLES)
    name = environ.get("HTTP_X_MS_CLIENT_PRINCIPAL_NAME", "").strip()
    encoded = environ.get("HTTP_X_MS_CLIENT_PRINCIPAL", "")
    if not encoded:
        raise QBError("Sign in with your Microsoft 365 account.", code="signin", status=401)
    try:
        principal = json.loads(base64.b64decode(encoded))
        claims = principal.get("claims", [])
    except (ValueError, AttributeError):
        raise QBError("Sign-in details could not be read.", code="signin", status=401)
    roles = {c.get("val") for c in claims if c.get("typ") in _ROLE_CLAIMS}
    # An app signed in with its own Entra identity (client credentials). JobLog and Billing are
    # Application-type roles, so only an app token can carry them. App Service may still fill in a
    # principal name for such a token, so look at the roles, not at whether a name is present.
    app_id = next((c.get("val") for c in claims if c.get("typ") in ("appid", "azp") and c.get("val")), "")
    if app_id and roles & set(SERVICE_ROLES):
        return User(f"app:{app_id}", roles & set(SERVICE_ROLES), service=True)
    if name:
        return User(name, roles & set(ALL_ROLES))
    raise QBError("Sign in with your Microsoft 365 account.", code="signin", status=401)
