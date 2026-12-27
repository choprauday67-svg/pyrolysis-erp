# Pyrolysis ERP

<!-- CI badge: change OWNER/REPO in both links if the repository moves. -->
[![CI](https://github.com/choprauday67-svg/pyrolysis-erp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/choprauday67-svg/pyrolysis-erp/actions/workflows/ci.yml)

A full-stack ERP and public website for **Harit Mangal Industries**, a tyre
pyrolysis and resource recovery plant in Gwalior, India. The plant turns waste
tyres into pyrolysis oil, carbon black and steel wire. This system runs the
business side: orders, GST invoicing, production, stock, payroll and monthly
financial reports.

**Live site:** <https://pyrolysis-erp-portable.vercel.app> (the ERP is behind a
sign-in; [run it locally with sample data](#try-it-with-sample-data) to look around)

| | |
|---|---|
| **Frontend** | React 19, TypeScript, Vite, Tailwind CSS v4, React Router 7 |
| **Backend** | Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2 Core, psycopg 3 |
| **Database** | PostgreSQL (Neon), 23 tables |
| **Documents** | ReportLab (PDF), openpyxl (Excel) |
| **Security** | JWT, bcrypt, role-based access, sign-in throttling, enforced CSP |
| **Delivery** | Vercel, Docker, GitHub Actions, 131 backend tests |

## Architecture

```mermaid
flowchart TB
    User["Admin / Accountant / Buyer"] --> SPA

    subgraph Vercel
        SPA["React 19 + TypeScript SPA<br/>Vite, Tailwind CSS"]
        API["FastAPI REST API<br/>105 routes in 18 modules"]
        Rules["Business rules<br/>GST, stock, payroll, finance"]
        Docs["Reporting services<br/>PDF: ReportLab, Excel: openpyxl"]
    end

    DB[("Neon PostgreSQL<br/>23 tables")]
    Zoho["Zoho Invoice API<br/>optional, off by default"]

    SPA -->|"JSON over HTTPS, JWT bearer token"| API
    API --> Rules
    API --> Docs
    Rules -->|"transactions, advisory locks"| DB
    Docs -->|"read"| DB
    Rules -.-> Zoho
```

The browser hides what a role can't do, but the server is the authority: every
request checks the token, then loads the user's current role and status from
the database.

## Roles

| Role | What they can do |
|---|---|
| **Admin** | Everything: approve and ship orders, production, payroll approval, prices, users and settings |
| **Accountant** | Invoices, expenses, customers, payment verification and reports; read-only on orders, production and stock |
| **Buyer** | Place orders, submit payment details, follow order status and download their own invoices |

Public registration always creates a Buyer. Changing a user's role, status or
password ends their existing sessions.

## Modules

- **Orders:** payment verification, approval, shipping, completion, rejection and refunds, with an event log for every change
- **GST invoicing:** CGST/SGST or IGST by place of supply, HSN codes, sequential numbers, PDF invoices; issued invoices are locked and can only be cancelled
- **Production batches:** planned, in progress, completed, with oil, carbon black and steel output
- **Inventory:** tyre receipts, finished stock and stock checks before a sale or shipment
- **Payroll:** salaries, advances, instalment deductions and monthly approval
- **Finance:** expenses, revenue, receivables and profit analytics
- **Reports:** GST sales register (PDF) and a formula-driven monthly profit workbook (Excel) that reconciles itself to the ERP's figures

## Hard Engineering Problems Solved

### 1. No duplicate invoice numbers, no overselling

Two people can approve an order or issue an invoice at the same moment. GST
invoice numbers must stay unique and sequential, and stock must not be sold twice.

- **Advisory locks:** the number is taken from a counter under a PostgreSQL
  transaction-level advisory lock, in the same transaction as the invoice. If the
  invoice fails, the number rolls back with it.
- **One stock lock:** shipping an order and recording a manual sale share a lock,
  so each stock check sees the other's result.
- **Compare-and-set:** status changes use `UPDATE ... WHERE status = <expected>`.
  If someone else got there first, no row changes and the API answers `409 Conflict`.

A later audit hardened this further, with a failing test written before each fix:

- **Concurrency:** batches, sales, receipts and accounts are read only after taking
  their lock, so an out-of-date save can't undo someone else's change, and two
  Admins can't remove each other.
- **Stock:** output that was already sold can't be edited away, and stock is compared
  in whole hundredths, so the exact remainder can be sold.
- **Payments:** a bank reference reused on another order needs a confirmed reason, and
  an order cancelled before its payment was checked can still be settled.

Parallel requests on a local PostgreSQL 17 confirm it. Rounds that ended with negative
stock or without an Admin fell from 100 of 100 to 0 of 100 when the requests were forced
to overlap ([results and limits](docs/RACE_RESULTS.md)).

Code: [`invoice_numbering.py`](backend_py/app/invoice_numbering.py),
[`bookings.py`](backend_py/app/routers/bookings.py),
[`stock.py`](backend_py/app/stock.py),
[`db.py`](backend_py/app/db.py)

### 2. No floating-point rounding errors in money

9% GST on ₹105.50 is ₹9.495, which should round to ₹9.50. Plain floating-point
rounding gave ₹9.49.

- Amounts are rounded, taxed and added up in whole **paise**, then stored in exact
  `NUMERIC(14,2)` columns.
- Orders and their invoices share one GST function, so the invoice total always
  equals the amount paid.
- The server recalculates every total and rejects a client figure that is more
  than one paisa off.

Code: [`money.py`](backend_py/app/money.py), [`gst.py`](backend_py/app/gst.py)

### 3. Replacing the whole stack without breaking the API contract

The first version was Node.js/Express with plain HTML and JavaScript. It was
moved to FastAPI, then React and TypeScript, one router at a time.

- URLs, status codes, JSON shapes and messages were kept. During the move, FastAPI
  responses were compared with the old Express code, including JavaScript number
  and date behaviour.
- Later, intentional API changes are recorded in
  [`KNOWN_ISSUES.md`](docs/KNOWN_ISSUES.md).
- 131 automated tests now guard the business rules: payroll, invoicing, refunds,
  stock, permissions, and PDF and Excel output.

Details: [`FASTAPI_MIGRATION.md`](docs/FASTAPI_MIGRATION.md)

## Screenshots

All names and figures are sample data from the mock app.

| Admin dashboard | Order details |
|:---:|:---:|
| ![Admin dashboard with sales, profit, oil output and stock](docs/screenshots/admin-dashboard.png) | ![Order details with GST breakdown and payment verification](docs/screenshots/order-details.png) |

| GST invoice | Reports |
|:---:|:---:|
| ![Issued GST invoice with CGST and SGST](docs/screenshots/gst-invoice.png) | ![Reports page with production and monthly profit](docs/screenshots/reports.png) |

| Payroll | Buyer portal |
|:---:|:---:|
| ![Payroll with salary advances to review](docs/screenshots/payroll.png) | ![Buyer portal with order status and today's rates](docs/screenshots/buyer-portal.png) |

## Run it locally

### Try it with sample data

Needs only Node.js 22. No database or backend.

```bash
cd web
npm install
npm run dev:mock
```

Open <http://localhost:5173/login> and sign in as `admin@mock.test`,
`accountant@mock.test` or `buyer@mock.test` with the password `mock-password`.
PDF and Excel downloads also need the backend's virtual environment (below).

### Full setup

Needs Python 3.12, Node.js 22 and a **new, empty** PostgreSQL database (local or a
Neon branch). Commands are for Windows; on macOS or Linux use `.venv/bin/` instead
of `.venv\Scripts\`.

1. Copy `backend/.env.example` to `backend/.env`. Set `DATABASE_URL`, and
   `JWT_SECRET` to at least 32 random characters. Set `NODE_ENV=development`.
2. Install, create the tables and start the API:

   ```bat
   cd backend_py
   python -m venv .venv
   .venv\Scripts\pip install -r requirements-dev.txt
   .venv\Scripts\python scripts\apply_schema.py
   .venv\Scripts\python -m uvicorn app.main:app --port 5000 --no-server-header
   ```

3. In a second terminal, start the frontend at <http://localhost:5173>:

   ```bat
   cd web
   npm install
   npm run dev
   ```

There are no default accounts. Create the first Admin from `backend_py`:

```bat
set TARGET_DATABASE_URL=postgresql://...
set ADMIN_EMAIL=you@example.com
set ADMIN_PASSWORD=your-own-strong-password
.venv\Scripts\python scripts\create_admin.py --url-env TARGET_DATABASE_URL --expect-host <database host>
```

For an existing database, apply the scripts in `backend/migrations/` in order
instead of `apply_schema.py`.

## Tests

From `backend_py`:

```bat
.venv\Scripts\python -m unittest tests.test_audit_fixes tests.test_hardening_phase1 tests.test_invoice_pdf tests.test_payroll tests.test_reports_exports
```

The tests need no database or secrets: every real connection is blocked and they
run on in-memory SQLite. GitHub Actions runs the suite on every push and pull
request to `main`.

SQLite can't test PostgreSQL's locking under real simultaneous use. Four more tests
in `tests/test_race_postgres.py` do that on a local PostgreSQL server; without
`RACE_TEST_DATABASE_URL` they are skipped, also in GitHub Actions
([how to run them](docs/RACE_RESULTS.md#run-it-again)).

Frontend checks, from `web`: `npm run build` and `npm run lint`.

## Project layout

| Folder | Contents |
|---|---|
| `web/` | React frontend and its mock API ([README](web/README.md)) |
| `backend_py/` | FastAPI service, PDF and Excel generators, tests |
| `backend/` | PostgreSQL schema, migrations and data checks |
| `api/` | Vercel entry point for the API |
| `docs/` | Migration notes, release steps and known issues |
