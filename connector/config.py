"""Settings. On a desktop they come from settings.txt; when hosted they come from
environment variables named QB_<NAME> (which Azure fills from Key Vault)."""
import os
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent



def _read_settings():
    values = {}
    path = pathlib.Path(os.environ.get("QB_SETTINGS_FILE", ROOT / "settings.txt"))
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip().upper()] = value.strip()
    return values


_settings = _read_settings()


def get(name, default=""):
    return os.environ.get("QB_" + name) or _settings.get(name) or default


# The QuickBooks files this connector links to, as key=Name pairs separated by ";".
# Add a file by adding a pair (keys: letters, digits, dash). The key is what the job
# register uses to say which file a customer belongs to; never change a key once used.
DEFAULT_COMPANIES = "labs=LA Bunker Surveyors;labs-sg=LA Singapore Bunker Surveyors"


def _companies(text):
    found = {}
    for pair in text.split(";"):
        if "=" in pair:
            key, label = (part.strip() for part in pair.split("=", 1))
            if key and label:
                found[key] = label
    return found


COMPANIES = _companies(get("COMPANIES", DEFAULT_COMPANIES))

# Currency given to new customers in a file when the request leaves it blank, as key=CODE pairs.
# labs-sg keeps its books in SGD with Multicurrency on, but bills customers in USD; a blank
# currency there would mean SGD, which QuickBooks never lets you change afterwards.
DEFAULT_CURRENCIES = {k: v.upper() for k, v in
                      _companies(get("DEFAULT_CURRENCIES", "labs-sg=USD")).items() if k in COMPANIES}

CLIENT_ID = get("CLIENT_ID")
CLIENT_SECRET = get("CLIENT_SECRET")
ENVIRONMENT = get("ENVIRONMENT", "sandbox").lower()
PORT = int(get("PORT", "3000"))
REDIRECT_URI = get("REDIRECT_URI", f"http://localhost:{PORT}/callback")

# Storage. DATABASE_URL (PostgreSQL) when hosted; a local file otherwise.
DATABASE_URL = get("DATABASE_URL")
DB_PATH = pathlib.Path(get("DB_PATH", str(ROOT / "data" / "connector.db")))
# Key used to encrypt the QuickBooks access stored in the database.
TOKEN_KEY = get("TOKEN_KEY")

# Sign-in. "local": desktop testing, the user types their name and may do everything.
# "entra": hosted behind Azure App Service sign-in with Microsoft 365 accounts and roles.
AUTH_MODE = get("AUTH_MODE", "local").lower()

AUTH_URL = get("AUTH_URL", "https://appcenter.intuit.com/connect/oauth2")
TOKEN_URL = get("TOKEN_URL", "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer")
API_BASE = get(
    "API_BASE",
    "https://quickbooks.api.intuit.com"
    if ENVIRONMENT == "production"
    else "https://sandbox-quickbooks.api.intuit.com",
)
SCOPE = "com.intuit.quickbooks.accounting"
MINOR_VERSION = get("MINOR_VERSION", "75")
PAGE_SIZE = int(get("PAGE_SIZE", "1000"))


def problems():
    """Settings that would make a hosted deployment unsafe. Checked at startup."""
    found = []
    if not COMPANIES or not all(re.fullmatch(r"[A-Za-z0-9-]+", k) for k in COMPANIES):
        found.append("COMPANIES must list key=Name pairs; keys may use letters, digits and dashes.")
    if AUTH_MODE not in ("local", "entra"):
        found.append("AUTH_MODE must be 'local' or 'entra'.")
    if AUTH_MODE == "entra" or ENVIRONMENT == "production":
        if AUTH_MODE != "entra":
            found.append("Production requires AUTH_MODE=entra (Microsoft 365 sign-in).")
        if not TOKEN_KEY:
            found.append("TOKEN_KEY is required so QuickBooks access is stored encrypted.")
        if not DATABASE_URL:
            found.append("DATABASE_URL is required when hosted.")
        if not REDIRECT_URI.startswith("https://"):
            found.append("REDIRECT_URI must be the https address of the hosted app.")
    return found
