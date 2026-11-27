# LABS QuickBooks Connector

Manages customers across any number of QuickBooks Online files. The list is the
`COMPANIES` setting (in `settings.txt`, or `QB_COMPANIES` when hosted), as key=Name pairs:

    COMPANIES=labs=LA Bunker Surveyors;labs-sg=LA Singapore Bunker Surveyors

Add a file by adding a pair, then restart and click Connect for it.

New customers in a file get a default currency when the request leaves it blank, set by
`DEFAULT_CURRENCIES` (`QB_DEFAULT_CURRENCIES` when hosted), default `labs-sg=USD`: the
Singapore file keeps its books in SGD but bills in USD, and QuickBooks never allows changing
a customer's currency. Search results flag any customer in that file with another currency. Never change a key
once used; the job register stores it.

It runs on one computer and is reachable only from that computer. It is a test build for
the Intuit sandbox; see "Before using real files" below.

## Setup (once)

1. Install Python 3.9 or newer from https://www.python.org/downloads/ (Windows: tick
   "Add python.exe to PATH" in the installer). Nothing else needs installing.
2. In the Intuit developer portal, open the app > Keys & credentials > Development.
   Confirm the Redirect URI `http://localhost:3000/callback` is listed.
3. Open `settings.txt`, paste the Client Secret after `CLIENT_SECRET=`, and save.

## Run

- Windows: double-click `start-windows.bat`
- Mac: right-click `start-mac.command` > Open (first time only, then double-click)

A browser tab opens at http://localhost:3000. Keep the black window open while using it.

## First test

1. Click **Connect to QuickBooks** under LA Bunker Surveyors and pick your first sandbox company.
2. Do the same under LA Singapore Bunker Surveyors and pick the second sandbox company.
   The page shows which QuickBooks company each slot is linked to, and refuses to link
   the same company twice.
3. Click **Sync customers** on each.
4. Search, request a new customer, approve it, then check it appears in the sandbox company.

## What it does

- Syncs customers (active and inactive) from both files.
- Gives each real-world customer one Register ID, linked to its record in each file.
  Records are linked across files only when the names match exactly (ignoring case,
  spacing and punctuation).
- Warns about similar existing names when a new customer is requested.
- New customers go request > approve > created in QuickBooks. Nothing is written to
  QuickBooks without an approval.
- Updates details, makes customers inactive or active again (QuickBooks has no delete).
- Logs every connection, sync, request, approval and change.

## API (for the job register)

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/status` | Connection state of both files |
| POST | `/api/sync` | Body `{company?, actor}`. Pull customers from QuickBooks |
| GET | `/api/customers?q=&company=&inactive=1` | Search |
| GET | `/api/similar?name=` | Possible duplicates |
| GET | `/api/requests?status=pending` | List requests |
| POST | `/api/requests` | Body `{company, fields, actor}` |
| POST | `/api/requests/{id}/approve` | Body `{actor, fields?}`. Creates in QuickBooks |
| POST | `/api/requests/{id}/reject` | Body `{actor, note?}` |
| POST | `/api/requests/{id}/use-existing` | Body `{actor, customer_id}`. Close as an existing customer; nothing written to QuickBooks |
| POST | `/api/customers/{company}/{qb_id}` | Body `{fields, actor}`. Update |
| POST | `/api/customers/{company}/{qb_id}/active` | Body `{active, actor}` |
| GET | `/api/log` | Activity log |

`fields`: display_name, company_name, email, phone, addr_line1, addr_line2, city, state,
postal_code, country, currency, notes.

### For other LABS apps (app roles `JobLog` and `Billing`)

The job log signs in with its own Entra app identity and the `JobLog` app role. It can call
only these; every other page and action needs a person signed in.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/register/customers?q=&inactive=1` | `[{id, name, active}]`. id is the Register ID; active = active in any file |
| GET | `/api/register/customers?files=1` | Billing: adds `files: {company: {qb_id, display_name, active, currency}}` |
| GET | `/api/register/companies` | Billing: `[{company, realm_id}]` in settings order; realm_id is null if not connected |
| POST | `/api/sync` | Billing: body `{company?}`. Refresh from QuickBooks when an ID looks stale |
| GET | `/api/register/similar?name=` | Near-duplicate names, best first: `[{id, name, active, exact, score}]`, one per customer |
| POST | `/api/register/requests` | Body `{company, fields, requested_by, job_ref?}`. 201 `{request_id, status}`. 409 `{code:"exists", register_id}` or `{code:"pending", request_id}` |
| GET | `/api/register/requests?ids=1,2` | Up to 100. `[{request_id, status, register_id, merged, note, decided_at, job_ref}]`; status is pending, approved, rejected or not_found |

The GET customer lists are also open to any signed-in person.

## Desktop limits

- No sign-in on a desktop. "Your name" is typed, so anyone at that computer can approve.
- QuickBooks access is stored unencrypted in `data/connector.db`. Keep the folder private.
- Development keys only work with sandbox companies.

## Hosted mode (real QuickBooks files)

The same code runs hosted with Microsoft 365 sign-in, roles, PostgreSQL and encrypted
QuickBooks access. It refuses to start in production unless all of these are set.

Settings are environment variables (filled from Azure Key Vault):

| Variable | Value |
|---|---|
| `QB_ENVIRONMENT` | `production` |
| `QB_AUTH_MODE` | `entra` |
| `QB_CLIENT_ID`, `QB_CLIENT_SECRET` | Intuit Production keys |
| `QB_REDIRECT_URI` | `https://<app address>/callback` (also add it in the Intuit portal) |
| `QB_DATABASE_URL` | PostgreSQL connection string |
| `QB_TOKEN_KEY` | Encryption key. Generate once: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |

Start command: `gunicorn --bind=0.0.0.0:8000 --workers 1 --threads 8 --timeout 180 app:app`

Sign-in is done by Azure App Service Authentication ("Easy Auth") with Microsoft Entra,
set to require sign-in for every request. The app trusts the identity headers App Service
adds, so it must never be exposed without that in front of it.

Roles are app roles on the Entra app registration, assigned to people or groups:

| Role | Can do |
|---|---|
| (any signed-in staff) | Search, sync, request a new customer |
| `Approver` | Approve or reject requests, edit customers, make them inactive |
| `Admin` | Connect the QuickBooks files |

## Tests

- `python tests/test_flow.py`: desktop mode, whole flow against a stand-in for Intuit.
- `python tests/test_hosted.py`: hosted mode with PostgreSQL, encryption, sign-in and roles
  (needs `pip install -r requirements.txt pgserver`).
