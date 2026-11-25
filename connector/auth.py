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
ALL_ROLES = (APPROVER, ADMIN)

_ROLE_CLAIMS = ("roles", "http://schemas.microsoft.com/ws/2008/06/identity/claims/role")


class User:
    def __init__(self, name, roles):
        self.name = name
        self.roles = set(roles)

    def require(self, role):
        if role not in self.roles:
            raise QBError(f"Your account does not have the {role} role needed for this.",
                          code="forbidden", status=403)


def current_user(environ, typed_name=""):
    if config.AUTH_MODE != "entra":
        return User((typed_name or "").strip(), ALL_ROLES)
    name = environ.get("HTTP_X_MS_CLIENT_PRINCIPAL_NAME", "").strip()
    encoded = environ.get("HTTP_X_MS_CLIENT_PRINCIPAL", "")
    if not name or not encoded:
        raise QBError("Sign in with your Microsoft 365 account.", code="signin", status=401)
    try:
        principal = json.loads(base64.b64decode(encoded))
    except ValueError:
        raise QBError("Sign-in details could not be read.", code="signin", status=401)
    roles = {c.get("val") for c in principal.get("claims", []) if c.get("typ") in _ROLE_CLAIMS}
    return User(name, roles & set(ALL_ROLES))
